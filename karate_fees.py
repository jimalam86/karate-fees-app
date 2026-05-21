import os
import random
import string
from datetime import datetime, date
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, abort
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

# -----------------------------
# App setup
# -----------------------------
app = Flask(__name__)
app.secret_key = "your_secret_key"  # replace in production

# SQLite DB
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///karate_fees.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

# -----------------------------
# Models
# -----------------------------
class Student(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.String(20), unique=True, nullable=False)
    name = db.Column(db.String(100), nullable=False, unique=True)
    father_name = db.Column(db.String(100), nullable=True)
    dob = db.Column(db.Date, nullable=True)
    weight = db.Column(db.Float, nullable=True)
    grade = db.Column(db.String(50), nullable=True)
    blood_group = db.Column(db.String(10), nullable=True)
    enrollment_date = db.Column(db.Date, default=date.today, nullable=False)
    status = db.Column(db.String(20), default="active")  # active | expire_soon | expired | deactivated
    contact = db.Column(db.String(20), nullable=True)
    photo = db.Column(db.String(200), nullable=True)  # stored under /static/uploads
    monthly_fee = db.Column(db.Float, nullable=False, default=300.0)
    password_hash = db.Column(db.String(255), nullable=True)

    fees = db.relationship("Fee", backref="student", lazy=True, cascade="all,delete")


class Fee(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey("student.id"), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    paid_amount = db.Column(db.Float, default=0)
    status = db.Column(db.String(20), default="unpaid")  # unpaid | paid | overdue
    month = db.Column(db.String(20), nullable=False)     # "Jan".."Dec"
    year = db.Column(db.Integer, nullable=False)
    paid_on = db.Column(db.Date, nullable=True)

# -----------------------------
# Helpers & Filters
# -----------------------------
MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
MONTH_INDEX = {m: i + 1 for i, m in enumerate(MONTHS)}  # Jan->1 .. Dec->12

def generate_student_id() -> str:
    while True:
        candidate = "STU" + "".join(random.choices(string.digits, k=5))
        if not Student.query.filter_by(user_id=candidate).first():
            return candidate

def generate_random_password(length: int = 8) -> str:
    chars = string.ascii_letters + string.digits
    return "".join(random.choice(chars) for _ in range(length))

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "admin" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function

def student_login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "student_id" not in session:
            return redirect(url_for("student_login"))
        return f(*args, **kwargs)
    return decorated_function

@app.template_filter("age")
def age_filter(dob):
    if not dob:
        return ""
    t = date.today()
    return (t.year - dob.year) - ((t.month, t.day) < (dob.month, dob.day))

def _due_date(year: int, month_idx: int) -> date:
    # Due on the 7th of each month
    return date(year, month_idx, 7)

def _is_unpaid_past_due(student_id: int, year: int, month_name: str, today: date) -> bool:
    """True if this month is past due and still unpaid."""
    month_idx = MONTH_INDEX[month_name]
    fee = Fee.query.filter_by(student_id=student_id, month=month_name, year=year).first()
    due = _due_date(year, month_idx)
    if today < due:
        return False
    if not fee or fee.paid_amount < (fee.amount if fee else 0):
        return True
    return False

def _consecutive_past_due_unpaid_months(student: "Student", asof: date) -> int:
    """Count consecutive months (backwards from asof.month) that are past-due and unpaid."""
    year = asof.year
    join_y, join_m = student.enrollment_date.year, student.enrollment_date.month
    streak = 0
    for m_idx in range(asof.month, 0, -1):
        if (year < join_y) or (year == join_y and m_idx < join_m):
            break
        mname = MONTHS[m_idx - 1]
        if _is_unpaid_past_due(student.id, year, mname, asof):
            streak += 1
        else:
            break
    return streak

def _month_color_for_chip(student: "Student", year: int, month_name: str) -> str:
    """
    Chip color rules:
      - grey: before join OR future OR (current month before 7th and unpaid)
      - green: paid
      - yellow: exactly the two most recent consecutive past-due unpaid months
      - red: past-due unpaid months otherwise (1 month overdue or 3+ consecutive overdue)
    """
    month_idx = MONTH_INDEX[month_name]
    join_y, join_m = student.enrollment_date.year, student.enrollment_date.month
    today = date.today()

    # Before join or future
    if (year < join_y) or (year == join_y and month_idx < join_m):
        return "grey"
    if (year > today.year) or (year == today.year and month_idx > today.month):
        return "grey"

    fee = Fee.query.filter_by(student_id=student.id, month=month_name, year=year).first()

    # Paid
    if fee and fee.paid_amount >= fee.amount and fee.amount > 0:
        return "green"

    # Not paid
    due = _due_date(year, month_idx)
    if year == today.year and month_idx == today.month and today < due:
        return "grey"

    # Past due and unpaid
    streak = _consecutive_past_due_unpaid_months(student, today)
    if streak == 2:
        last1 = today.month
        last2 = today.month - 1
        if month_idx in (last1, last2):
            return "yellow"
        return "red"
    else:
        return "red"

def _compute_outstanding(student: "Student", asof: date) -> float:
    """
    Outstanding = sum of (amount - paid_amount) for all months from join up to as-of month
    that are past-due and unpaid. If a Fee row does not exist for a past-due month,
    we still add the student's monthly_fee for that month.
    """
    total = 0.0
    join_y, join_m = student.enrollment_date.year, student.enrollment_date.month
    for y in range(join_y, asof.year + 1):
        m_start = join_m if y == join_y else 1
        m_end = asof.month if y == asof.year else 12
        for m_idx in range(m_start, m_end + 1):
            mname = MONTHS[m_idx - 1]
            # skip if not past due
            if asof < _due_date(y, m_idx):
                continue
            fee = Fee.query.filter_by(student_id=student.id, month=mname, year=y).first()
            if fee:
                if fee.paid_amount < fee.amount:
                    total += (fee.amount - fee.paid_amount)
            else:
                # No fee row but month is past due -> count default monthly fee
                total += float(student.monthly_fee or 0.0)
    return round(total, 2)

def _compute_profile_status(student: Student):
    """
    Returns (months, colors, status_button_text, status_button_class).
    Rules:
      - 3+ consecutive past-due unpaid months => "Expired" (red) + persist student.status='expired'
      - exactly 2 => "Expire Soon" (yellow) + persist 'expire_soon'
      - exactly 1 => "Due" (red)  (student.status remains 'active')
      - 0 => "Active" (green)
    """
    today = date.today()
    year = today.year

    colors = [_month_color_for_chip(student, year, m) for m in MONTHS]
    streak = _consecutive_past_due_unpaid_months(student, today)

    if streak >= 3:
        if student.status != "expired":
            student.status = "expired"
            db.session.commit()
        return MONTHS, colors, "Expired", "btn btn-danger"
    if streak == 2:
        if student.status != "expire_soon":
            student.status = "expire_soon"
            db.session.commit()
        return MONTHS, colors, "Expire Soon", "btn btn-warning"
    if streak == 1:
        # Keep DB status 'active' but show red button as requested
        if student.status != "active":
            student.status = "active"
            db.session.commit()
        return MONTHS, colors, "Due", "btn btn-danger"

    if student.status != "active":
        student.status = "active"
        db.session.commit()
    return MONTHS, colors, "Active", "btn btn-success"

# -----------------------------
# Routes
# -----------------------------
@app.route("/")
@login_required
def home():
    return redirect(url_for("dashboard"))

# ---------- Admin Login ----------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        if username == "admin" and password == "admin123":
            session["admin"] = True
            return redirect(url_for("dashboard"))
        flash("Invalid credentials", "danger")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ---------- Student Login ----------
@app.route("/student_login", methods=["GET", "POST"])
def student_login():
    if request.method == "POST":
        user_id = request.form.get("user_id", "").strip()
        password = request.form.get("password", "")
        student = Student.query.filter_by(user_id=user_id).first()
        if student and student.password_hash and check_password_hash(student.password_hash, password):
            session["student_id"] = student.id
            return redirect(url_for("student_profile"))
        flash("Invalid Student ID or Password", "danger")
    return render_template("student_login.html")

# ---------- Dashboard ----------
@app.route("/dashboard")
@login_required
def dashboard():
    students = Student.query.all()

    today = date.today()
    students_data = []
    for s in students:
        outstanding = _compute_outstanding(s, today)
        students_data.append({"student": s, "outstanding": outstanding})

    # Overdue total (sum of all past-due unpaid months; includes months without Fee rows)
    total_overdue = sum(sd["outstanding"] for sd in students_data)

    return render_template(
        "dashboard.html",
        students=students_data,
        total_overdue=total_overdue,
        today=today,
        current_year=today.year,
    )

# ---------- Add Student ----------
@app.route("/add_student", methods=["GET", "POST"])
@login_required
def add_student():
    if request.method == "POST":
        # Block re-joining with the same name
        name = request.form["name"]
        if Student.query.filter_by(name=name).first():
            flash("A student with this name already exists. Re-joining with the same name is not allowed.", "danger")
            return redirect(url_for("dashboard"))

        father_name = request.form.get("father_name")
        dob = request.form.get("dob")
        weight = request.form.get("weight")
        grade = request.form.get("grade")
        blood_group = request.form.get("blood_group")
        contact = request.form.get("contact")
        monthly_fee = float(request.form.get("monthly_fee") or 300)

        enroll_str = request.form.get("enrollment_date")
        enrollment = datetime.strptime(enroll_str, "%Y-%m-%d").date() if enroll_str else date.today()

        # Enforce admission window: 1st–7th only
        if enrollment.day < 1 or enrollment.day > 7:
            flash("Admissions are allowed only between the 1st and 7th of each month. Please pick a date in that range.", "danger")
            return redirect(url_for("add_student"))

        # Auto-generate student ID
        user_id = generate_student_id()

        # Photo upload
        photo_file = request.files.get("photo")
        photo_filename = None
        if photo_file and photo_file.filename != "":
            photo_filename = user_id + "_" + photo_file.filename
            upload_path = os.path.join(app.static_folder, "uploads", photo_filename)
            os.makedirs(os.path.dirname(upload_path), exist_ok=True)
            photo_file.save(upload_path)

        # Password handling
        auto_generate = request.form.get("auto_generate") == "on"
        raw_password = request.form.get("password", "").strip()
        if auto_generate or not raw_password:
            raw_password = generate_random_password(8)
        password_hash = generate_password_hash(raw_password)

        new_student = Student(
            user_id=user_id,
            name=name,
            father_name=father_name,
            dob=datetime.strptime(dob, "%Y-%m-%d").date() if dob else None,
            weight=float(weight) if weight else None,
            grade=grade,
            blood_group=blood_group,
            contact=contact,
            photo=photo_filename,
            monthly_fee=monthly_fee,
            enrollment_date=enrollment,
            status="active",
            password_hash=password_hash,
        )
        db.session.add(new_student)
        db.session.commit()

        # Join month fee marked as PAID
        join_month = MONTHS[enrollment.month - 1]
        fee = Fee.query.filter_by(student_id=new_student.id, month=join_month, year=enrollment.year).first()
        if not fee:
            fee = Fee(
                student_id=new_student.id,
                amount=new_student.monthly_fee,
                status="paid",
                month=join_month,
                year=enrollment.year,
                paid_amount=new_student.monthly_fee,
                paid_on=enrollment
            )
            db.session.add(fee)
        else:
            fee.amount = new_student.monthly_fee
            fee.paid_amount = fee.amount
            fee.paid_on = enrollment
            fee.status = "paid"
        db.session.commit()

        flash(f"Student {name} added with ID {user_id}. Initial password: {raw_password}", "success")
        return redirect(url_for("dashboard"))

    return render_template("student_add.html")

# ---------- Edit Student ----------
@app.route("/student_edit/<int:student_id>", methods=["GET", "POST"])
@login_required
def student_edit(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)

    if request.method == "POST":
        new_name = request.form.get("name") or student.name
        if new_name != student.name:
            if Student.query.filter(Student.name == new_name, Student.id != student.id).first():
                flash("Another student already uses that name.", "danger")
                return redirect(url_for("student_edit", student_id=student.id))
            student.name = new_name

        student.father_name = request.form.get("father_name")
        dob = request.form.get("dob")
        student.dob = datetime.strptime(dob, "%Y-%m-%d").date() if dob else None
        weight = request.form.get("weight")
        student.weight = float(weight) if weight else None
        student.grade = request.form.get("grade")
        student.blood_group = request.form.get("blood_group")
        student.contact = request.form.get("contact")
        mf = request.form.get("monthly_fee")
        if mf: student.monthly_fee = float(mf)

        # Password change (optional)
        new_password = request.form.get("new_password", "").strip()
        if new_password:
            student.password_hash = generate_password_hash(new_password)

        # Photo update
        photo_file = request.files.get("photo")
        if photo_file and photo_file.filename != "":
            photo_filename = student.user_id + "_" + photo_file.filename
            upload_path = os.path.join(app.static_folder, "uploads", photo_filename)
            os.makedirs(os.path.dirname(upload_path), exist_ok=True)
            photo_file.save(upload_path)
            student.photo = photo_filename

        db.session.commit()
        flash("Student updated.", "success")
        return redirect(url_for("dashboard"))

    return render_template("student_edit.html", student=student)

# ---------- Student Profile ----------
@app.route("/student_profile")
@student_login_required
def student_profile():
    sid = session.get("student_id")
    student = db.session.get(Student, sid)
    if not student:
        session.pop("student_id", None)
        flash("Student not found. Please open profile from Dashboard.", "warning")
        return redirect(url_for("dashboard"))

    months, colors, btn_text, btn_class = _compute_profile_status(student)
    today = date.today()
    outstanding = _compute_outstanding(student, today)

    return render_template(
        "student_profile.html",
        student=student,
        months=months,
        month_statuses=colors,      # 'grey' | 'green' | 'yellow' | 'red'
        status_button_text=btn_text,
        status_button_class=btn_class,
        current_year=today.year,
        outstanding=outstanding,
    )

@app.route("/student_profile/<int:student_id>")
@login_required
def student_profile_by_id(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)
    session["student_id"] = student_id
    return redirect(url_for("student_profile"))

# ---------- Student Details ----------
@app.route("/student_details/<int:student_id>")
@login_required
def student_details(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)
    return render_template("student_details.html", student=student)

# ---------- Pay Fee ----------
@app.route("/pay_fee/<int:student_id>", methods=["GET", "POST"])
@login_required
def pay_fee(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)

    if request.method == "POST":
        month = request.form.get("month")
        year = int(request.form.get("year"))
        paid_on_str = request.form.get("paid_on")
        paid_on = datetime.strptime(paid_on_str, "%Y-%m-%d").date() if paid_on_str else date.today()

        fee = Fee.query.filter_by(student_id=student.id, month=month, year=year).first()
        if not fee:
            fee = Fee(student_id=student.id, month=month, year=year, amount=student.monthly_fee)
            db.session.add(fee)

        fee.paid_amount = fee.amount
        fee.paid_on = paid_on
        fee.status = "paid"
        db.session.commit()
        flash(f"Marked {month} {year} as paid for {student.name}.", "success")
        return redirect(url_for("dashboard"))

    years = list(range(date.today().year - 1, date.today().year + 2))
    return render_template("pay_fee.html", student=student, months=MONTHS, years=years, today=date.today())

# ---------- Fees table ----------
@app.route("/student_fees/<int:student_id>")
@login_required
def student_fees(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)
    fees = Fee.query.filter_by(student_id=student_id).all()
    total_due = sum(f.amount for f in fees)
    total_paid = sum(f.paid_amount for f in fees)
    total_outstanding = total_due - total_paid
    return render_template(
        "student_fees.html",
        student=student,
        fees=fees,
        total_due=total_due,
        total_paid=total_paid,
        total_outstanding=total_outstanding,
    )

# ---------- ID Card ----------
@app.route("/student_idcard/<int:student_id>")
@login_required
def student_idcard(student_id):
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)
    return render_template("student_idcard.html", student=student, today=date.today())

# ---------- Global Settings (upload signature) ----------
@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    signature_exists = os.path.exists(os.path.join(app.static_folder, "signature.png"))
    if request.method == "POST":
        sig = request.files.get("signature")
        if sig and sig.filename:
            path = os.path.join(app.static_folder, "signature.png")
            os.makedirs(app.static_folder, exist_ok=True)
            sig.save(path)
            flash("Signature uploaded.", "success")
            return redirect(url_for("settings"))
        flash("Please choose a file.", "warning")
    return render_template("settings.html", signature_exists=signature_exists)

# ---------- Reports ----------
@app.route("/reports")
@login_required
def reports():
    students = Student.query.all()
    data = []
    for s in students:
        total_due = sum(f.amount for f in s.fees)
        total_paid = sum(f.paid_amount for f in s.fees)
        outstanding = _compute_outstanding(s, date.today())
        data.append({
            "student": s,
            "total_due": total_due,
            "total_paid": total_paid,
            "outstanding": outstanding
        })
    return render_template("reports.html", students=data)

# -----------------------------
# Main
# -----------------------------
if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True)
