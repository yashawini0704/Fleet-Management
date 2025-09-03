from datetime import datetime, timedelta, date
import os
from typing import List, Optional, Dict, Any

from dateutil.relativedelta import relativedelta
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    send_from_directory,
    session,
)
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Text,
    Boolean,
    func,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker, scoped_session
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from apscheduler.schedulers.background import BackgroundScheduler  # type: ignore
except Exception:
    BackgroundScheduler = None  # type: ignore


# Completed tasks:
# - Set up Flask app, SQLAlchemy models, and DB seeding
# - Implement task generation based on intervals for next 30 days
# - Implement smart technician assignment with depot and capacity rules
# - Add login, roles (admin/technician), base layout and guarded views
# - Add top navigation tabs for admin views
# - Implement Fleet Management page with vehicle CRUD
# - Implement Task Generation page with generate controls and preview
# - Implement Task Assignments page with metrics and assign action
# - Integrate Gemini AI for task generation and assignment
# - Build dashboard showing overdue tasks, workloads, and completed views
# - Add button/action to generate tasks and demo flow end-to-end
# - Create technician UI to view tasks and submit completion with photos/parts/signature

# ----------------------------
# App and DB setup
# ----------------------------
app = Flask(__name__)
app.secret_key = "dev-secret-key"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "fleet.db")
UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")
STATIC_FOLDER = os.path.join(BASE_DIR, "static")
TEMPLATES_FOLDER = os.path.join(BASE_DIR, "templates")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(STATIC_FOLDER, exist_ok=True)
os.makedirs(TEMPLATES_FOLDER, exist_ok=True)


def log_msg(log: Optional[List[str]], message: str) -> None:
    """Append message to provided list for UI, else print to console.

    This allows background jobs (no request context) to still log to console,
    while routes can pass a list and later flash the messages to the UI.
    """
    if log is not None:
        log.append(message)
    else:
        # Silence console output as requested; no-op when no log collector is provided
        pass


# Max active tasks allowed per technician (configurable via env)
# Requirement: limit to 3 active tasks per technician by default
MAX_ACTIVE_TASKS_PER_TECH = int(os.environ.get("MAX_ACTIVE_TASKS_PER_TECH", "3"))


def _get_database_url() -> str:
    # Force local SQLite database
    db_path = os.path.join(BASE_DIR, "fleet.db")
    return f"sqlite:///{db_path}"


DATABASE_URL = _get_database_url()

# Configure engine conditionally based on driver
if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    # For Postgres (e.g., Supabase), typical URL includes sslmode=require
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)

SessionLocal = scoped_session(
    sessionmaker(bind=engine, autoflush=False, autocommit=False)
)
Base = declarative_base()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
try:
    import google.generativeai as genai  # type: ignore
except Exception:
    genai = None  # type: ignore

# Supabase integration removed; using local storage only


# ----------------------------
# Models
# ----------------------------
class Vehicle(Base):
    __tablename__ = "vehicles"

    id = Column(Integer, primary_key=True)
    vehicle_id = Column(String, unique=True, nullable=False)
    vehicle_type = Column(String, nullable=False)
    depot = Column(String, nullable=False)
    mileage = Column(Integer, nullable=False, default=0)
    last_service_date = Column(Date, nullable=False)
    service_interval = Column(String, nullable=False)  # Weekly, Bi-weekly, Monthly

    tasks = relationship("MaintenanceTask", back_populates="vehicle")


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String, unique=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, nullable=False)  # admin or technician
    technician_id = Column(Integer, ForeignKey("technicians.id"), nullable=True)

    technician = relationship("Technician", uselist=False)


class Technician(Base):
    __tablename__ = "technicians"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    depot = Column(String, nullable=False)

    tasks = relationship("MaintenanceTask", back_populates="technician")


class MaintenanceTask(Base):
    __tablename__ = "maintenance_tasks"

    id = Column(Integer, primary_key=True)
    vehicle_id_fk = Column(Integer, ForeignKey("vehicles.id"), nullable=False)
    due_date = Column(Date, nullable=False)
    status = Column(
        String, nullable=False, default="pending"
    )  # pending, in_progress, completed
    assigned_technician_id = Column(
        Integer, ForeignKey("technicians.id"), nullable=True
    )
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    signature = Column(String, nullable=True)
    notes = Column(Text, nullable=True)
    before_photo = Column(String, nullable=True)
    after_photo = Column(String, nullable=True)

    vehicle = relationship("Vehicle", back_populates="tasks")
    technician = relationship("Technician", back_populates="tasks")
    parts = relationship(
        "TaskPart", back_populates="task", cascade="all, delete-orphan"
    )


class TaskPart(Base):
    __tablename__ = "task_parts"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("maintenance_tasks.id"), nullable=False)
    part_name = Column(String, nullable=False)
    quantity = Column(Integer, nullable=False, default=1)

    task = relationship("MaintenanceTask", back_populates="parts")


# ----------------------------
# Seed data and utility
# ----------------------------
PART_CATALOG = [
    "Oil filter",
    "Brake pads",
    "Tires",
    "Air filter",
    "Spark plugs",
    "Brake fluid",
    "Engine oil",
]


def ensure_sample_vehicles(db, log: Optional[List[str]] = None) -> int:
    """If no vehicles exist, create a small sample fleet and return count created."""
    existing = db.query(Vehicle).count()
    if existing > 0:
        return 0
    from random import randint

    today = date.today()
    vehicles = [
        Vehicle(
            vehicle_id="TRK-101",
            vehicle_type="Truck",
            depot="Depot A",
            mileage=randint(50000, 150000),
            last_service_date=today - relativedelta(days=7),
            service_interval="Weekly",
        ),
        Vehicle(
            vehicle_id="VAN-201",
            vehicle_type="Van",
            depot="Depot B",
            mileage=randint(30000, 120000),
            last_service_date=today - relativedelta(days=14),
            service_interval="Bi-weekly",
        ),
        Vehicle(
            vehicle_id="CAR-301",
            vehicle_type="Car",
            depot="Depot C",
            mileage=randint(20000, 100000),
            last_service_date=today - relativedelta(months=1),
            service_interval="Monthly",
        ),
        Vehicle(
            vehicle_id="TRK-102",
            vehicle_type="Truck",
            depot="Depot A",
            mileage=randint(60000, 140000),
            last_service_date=today - relativedelta(days=10),
            service_interval="Weekly",
        ),
        Vehicle(
            vehicle_id="VAN-202",
            vehicle_type="Van",
            depot="Depot B",
            mileage=randint(40000, 110000),
            last_service_date=today - relativedelta(days=20),
            service_interval="Bi-weekly",
        ),
    ]
    db.add_all(vehicles)
    db.commit()
    log_msg(log, f"Seeded {len(vehicles)} sample vehicles because none existed.")
    return len(vehicles)


# Dynamic technician seeding removed; seed only in init_db_with_seed


def interval_to_delta(interval: str) -> relativedelta:
    interval_lower = interval.strip().lower()
    if interval_lower == "weekly":
        return relativedelta(weeks=1)
    if interval_lower in ("bi-weekly", "biweekly"):
        return relativedelta(weeks=2)
    if interval_lower == "monthly":
        return relativedelta(months=1)
    # default
    return relativedelta(weeks=1)


def drop_all_tables():
    Base.metadata.drop_all(bind=engine)


def init_db_with_seed():
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        if db.query(Vehicle).count() == 0:
            vehicles = [
                Vehicle(
                    vehicle_id="TRK-001",
                    vehicle_type="Truck",
                    depot="Depot A",
                    mileage=124000,
                    last_service_date=date.today() - relativedelta(weeks=1),
                    service_interval="Weekly",
                ),
                Vehicle(
                    vehicle_id="TRK-002",
                    vehicle_type="Truck",
                    depot="Depot A",
                    mileage=99000,
                    last_service_date=date.today() - relativedelta(weeks=2),
                    service_interval="Bi-weekly",
                ),
                Vehicle(
                    vehicle_id="VAN-205",
                    vehicle_type="Van",
                    depot="Depot B",
                    mileage=54000,
                    last_service_date=date.today() - relativedelta(months=1),
                    service_interval="Monthly",
                ),
                Vehicle(
                    vehicle_id="VAN-315",
                    vehicle_type="Van",
                    depot="Depot B",
                    mileage=67000,
                    last_service_date=date.today() - relativedelta(weeks=1),
                    service_interval="Weekly",
                ),
                Vehicle(
                    vehicle_id="CAR-120",
                    vehicle_type="Car",
                    depot="Depot A",
                    mileage=30200,
                    last_service_date=date.today() - relativedelta(weeks=2),
                    service_interval="Bi-weekly",
                ),
                Vehicle(
                    vehicle_id="MOTO-050",
                    vehicle_type="Motorcycle",
                    depot="Field Office",
                    mileage=8800,
                    last_service_date=date.today() - relativedelta(weeks=1),
                    service_interval="Weekly",
                ),
                Vehicle(
                    vehicle_id="TRK-010",
                    vehicle_type="Truck",
                    depot="Depot B",
                    mileage=150230,
                    last_service_date=date.today() - relativedelta(months=1),
                    service_interval="Monthly",
                ),
                Vehicle(
                    vehicle_id="CAR-220",
                    vehicle_type="Car",
                    depot="Field Office",
                    mileage=45000,
                    last_service_date=date.today() - relativedelta(weeks=1),
                    service_interval="Weekly",
                ),
                Vehicle(
                    vehicle_id="VAN-120",
                    vehicle_type="Van",
                    depot="Depot A",
                    mileage=72100,
                    last_service_date=date.today() - relativedelta(weeks=3),
                    service_interval="Bi-weekly",
                ),
                Vehicle(
                    vehicle_id="MOTO-090",
                    vehicle_type="Motorcycle",
                    depot="Depot B",
                    mileage=12000,
                    last_service_date=date.today() - relativedelta(weeks=1),
                    service_interval="Weekly",
                ),
            ]
            db.add_all(vehicles)

        if db.query(Technician).count() == 0:
            technicians = [
                Technician(name="Alice", depot="Depot A"),
                Technician(name="Bob", depot="Depot A"),
                Technician(name="Charlie", depot="Depot B"),
                Technician(name="Diana", depot="Depot B"),
                Technician(name="Eve", depot="Field Office"),
                Technician(name="Tech-06", depot="Depot C"),
                Technician(name="Tech-07", depot="Depot A"),
                Technician(name="Tech-08", depot="Depot B"),
                Technician(name="Tech-09", depot="Depot C"),
                Technician(name="Tech-10", depot="Depot A"),
            ]
            db.add_all(technicians)

        db.flush()

        # Ensure admin exists
        if db.query(User).filter_by(username="admin").first() is None:
            db.add(
                User(
                    username="admin",
                    password_hash=generate_password_hash("admin123"),
                    role="admin",
                )
            )

        # Ensure ALL technicians have credentials: <technician_name_lower>123
        techs_all = db.query(Technician).all()
        for t in techs_all:
            uname = t.name.lower()
            if db.query(User).filter_by(username=uname).first() is None:
                db.add(
                    User(
                        username=uname,
                        password_hash=generate_password_hash(f"{uname}123"),
                        role="technician",
                        technician_id=t.id,
                    )
                )

        db.commit()
    finally:
        db.close()


# ----------------------------
# Automation with Scheduler
# ----------------------------
def start_scheduler():
    """Start background jobs for automatic generation and assignment."""
    if BackgroundScheduler is None:
        log_msg(
            None,
            "APScheduler not installed; background automation disabled. Install 'apscheduler' to enable.",
        )
        return
    scheduler = BackgroundScheduler()

    # Generate tasks daily at 02:05 local time (avoid 0th minute)
    scheduler.add_job(
        generate_tasks_for_next_month,
        trigger="cron",
        hour=2,
        minute=5,
        id="daily_generate_tasks",
        replace_existing=True,
    )

    # Assign tasks every 15 minutes, but delay initial run to avoid 0th second
    scheduler.add_job(
        assign_tasks_smart,
        trigger="interval",
        minutes=15,
        id="interval_assign_tasks",
        replace_existing=True,
        next_run_time=datetime.utcnow() + timedelta(minutes=3),
    )

    # Delay any startup job to avoid immediate 0th second execution
    scheduler.add_job(
        ensure_upcoming_tasks_auto,
        trigger="date",
        run_date=datetime.utcnow() + timedelta(minutes=2),
        id="startup_ensure_tasks",
        replace_existing=True,
    )

    scheduler.start()
    log_msg(
        None,
        "Scheduler started: daily generation at 02:00, assignment every 15 minutes",
    )


# ----------------------------
# Business logic
# ----------------------------
def compute_upcoming_due_dates(
    last_service: date, interval: str, days_ahead: int = 30
) -> List[date]:
    dates: List[date] = []
    step = interval_to_delta(interval)
    next_date = last_service + step
    end_date = date.today() + relativedelta(days=days_ahead)
    while next_date <= end_date:
        dates.append(next_date)
        next_date = next_date + step
    return dates


def generate_tasks_for_next_month(log: Optional[List[str]] = None) -> int:
    db = SessionLocal()
    created = 0
    try:
        vehicles = db.query(Vehicle).all()
        if not vehicles:
            # Auto-seed vehicles when database is empty
            ensure_sample_vehicles(db, log)
            vehicles = db.query(Vehicle).all()
            if not vehicles:
                log_msg(log, "No vehicles found in database after seeding attempt")
                return 0

        log_msg(log, f"Found {len(vehicles)} vehicles to process")

        # If Gemini is available and API key provided, use AI planning, else deterministic fallback
        if genai and GEMINI_API_KEY:
            log_msg(log, "Using Gemini AI for task generation...")
            genai.configure(api_key=GEMINI_API_KEY)
            model = genai.GenerativeModel("gemini-1.5-flash")
            payload = [
                {
                    "vehicle_id": v.vehicle_id,
                    "id": v.id,
                    "last_service_date": v.last_service_date.isoformat(),
                    "service_interval": v.service_interval,
                }
                for v in vehicles
            ]
            prompt = (
                "Given a list of vehicles with last_service_date and service_interval (Weekly, Bi-weekly, Monthly), "
                "return JSON mapping vehicle internal id to a list of ISO dates for all due dates within the next 30 days. "
                'Only output JSON with the shape {"plan":[{"id":number,"dates":["YYYY-MM-DD",...]}]} with no extra text.'
            )
            try:
                resp = model.generate_content(
                    [
                        prompt,
                        str(payload),
                    ]
                )
                raw_text = resp.text if hasattr(resp, "text") else ""
                log_msg(log, f"AI Response: {raw_text[:200]}...")

                # Robust JSON extraction (strip prose/backticks)
                import json, re

                m = re.search(r"\{[\s\S]*\}", raw_text)
                text = m.group(0) if m else raw_text
                data = json.loads(text)

                for item in data.get("plan", []):
                    vid = int(item.get("id"))
                    for d in item.get("dates", []):
                        try:
                            due = date.fromisoformat(d)
                            exists = (
                                db.query(MaintenanceTask)
                                .filter(MaintenanceTask.vehicle_id_fk == vid)
                                .filter(MaintenanceTask.due_date == due)
                                .first()
                            )
                            if exists is None:
                                db.add(
                                    MaintenanceTask(
                                        vehicle_id_fk=vid,
                                        due_date=due,
                                        status="pending",
                                    )
                                )
                                created += 1
                        except ValueError as e:
                            log_msg(log, f"Invalid date format: {d}, error: {e}")
                            continue

                log_msg(log, f"AI generated {created} tasks")

            except Exception as e:
                log_msg(
                    log, f"AI generation failed: {e}, falling back to deterministic"
                )
                created = 0  # Reset for fallback

        # If AI produced nothing or failed, ensure deterministic generation still runs
        if created == 0:
            log_msg(log, "Using deterministic task generation for next 30 days...")
            for v in vehicles:
                due_dates = compute_upcoming_due_dates(
                    v.last_service_date, v.service_interval, 30
                )
                log_msg(
                    log,
                    f"Vehicle {v.vehicle_id} ({v.service_interval}): {len(due_dates)} due dates",
                )
                for due in due_dates:
                    exists = (
                        db.query(MaintenanceTask)
                        .filter(MaintenanceTask.vehicle_id_fk == v.id)
                        .filter(MaintenanceTask.due_date == due)
                        .first()
                    )
                    if exists is None:
                        db.add(
                            MaintenanceTask(
                                vehicle_id_fk=v.id, due_date=due, status="pending"
                            )
                        )
                        created += 1
                        log_msg(log, f"  ✅ Created task for {v.vehicle_id} on {due}")
                    else:
                        log_msg(
                            log, f"  ℹ️ Task already exists for {v.vehicle_id} on {due}"
                        )

        # Strict idempotency: do not extend horizon; it's OK to create 0
        log_msg(log, f"Total tasks created: {created}")
        db.commit()
        return created

    except Exception as e:
        log_msg(log, f"Error in generate_tasks_for_next_month: {e}")
        db.rollback()
        return 0
    finally:
        db.close()


def ensure_upcoming_tasks_auto():
    """Auto-create upcoming tasks if none exist within the next 30 days."""
    db = SessionLocal()
    try:
        today = date.today()
        exists = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.due_date >= today)
            .filter(MaintenanceTask.due_date <= today + relativedelta(days=30))
            .count()
        )
        if exists == 0:
            generate_tasks_for_next_month()
    finally:
        db.close()


def ensure_upcoming_tasks_topup(days_ahead: int = 30, log: Optional[List[str]] = None):
    """Ensure tasks are scheduled up to 'days_ahead' from today; if not, top-up generation.

    Uses Gemini-based generation when configured; otherwise deterministic fallback.
    Safe to call repeatedly because generation checks for duplicates.
    """
    db = SessionLocal()
    try:
        today = date.today()
        target_end = today + relativedelta(days=days_ahead)
        max_due = (
            db.query(func.max(MaintenanceTask.due_date))
            .filter(MaintenanceTask.due_date >= today)
            .scalar()
        )
        if max_due is None or max_due < target_end:
            log_msg(log, f"Top-up generation: extending schedule to {target_end}")
            generate_tasks_for_next_month(log)
    finally:
        db.close()


def get_active_task_count(db, tech_id: int) -> int:
    return (
        db.query(MaintenanceTask)
        .filter(MaintenanceTask.assigned_technician_id == tech_id)
        .filter(MaintenanceTask.status.in_(["pending", "in_progress"]))
        .count()
    )


def assign_tasks_smart(log: Optional[List[str]] = None) -> int:
    db = SessionLocal()
    assigned_count = 0
    try:
        # No dynamic technician seeding; technicians are seeded only in init_db_with_seed
        unassigned = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.assigned_technician_id.is_(None))
            .filter(MaintenanceTask.status == "pending")
            .order_by(MaintenanceTask.due_date.asc())
            .all()
        )

        if not unassigned:
            log_msg(log, "No unassigned tasks found")
            return 0

        log_msg(log, f"Found {len(unassigned)} unassigned tasks to assign")

        techs = db.query(Technician).all()
        if not techs:
            log_msg(log, "No technicians found")
            return 0

        log_msg(log, f"Found {len(techs)} technicians")

        techs_by_depot: Dict[str, List[Technician]] = {}
        for t in techs:
            techs_by_depot.setdefault(t.depot, []).append(t)

        # Persisted current active load per tech at start of assignment
        current_loads: Dict[int, int] = {
            t.id: get_active_task_count(db, t.id) for t in techs
        }

        # Helper function to get available technicians sorted by workload
        def available_sorted(ts: List[Technician]) -> List[Technician]:
            with_counts = [(t, get_active_task_count(db, t.id)) for t in ts]
            with_counts = [
                (t, c) for (t, c) in with_counts if c < MAX_ACTIVE_TASKS_PER_TECH
            ]  # capacity check
            with_counts.sort(key=lambda x: x[1])  # Sort by current workload
            return [t for (t, _) in with_counts]

        # Try AI assignment first if available
        if genai and GEMINI_API_KEY:
            log_msg(log, "Using Gemini AI for task assignment...")
            try:
                genai.configure(api_key=GEMINI_API_KEY)
                model = genai.GenerativeModel("gemini-1.5-flash")
                payload = {
                    "unassigned": [
                        {
                            "task_id": t.id,
                            "vehicle_depot": t.vehicle.depot,
                            "due_date": t.due_date.isoformat(),
                        }
                        for t in unassigned
                    ],
                    "technicians": [
                        {
                            "id": te.id,
                            "name": te.name,
                            "depot": te.depot,
                            "active_tasks": get_active_task_count(db, te.id),
                        }
                        for te in techs
                    ],
                    "capacity": 3,
                }
                prompt = (
                    "Assign each unassigned task to a technician with same depot if possible, "
                    "respecting max capacity per technician, balancing workload. Return JSON only: "
                    '{"assignments":[{"task_id":number,"technician_id":number}]}'
                )

                resp = model.generate_content([prompt, str(payload)])
                raw_text = resp.text if hasattr(resp, "text") else ""
                import json, re

                # Robust JSON extraction to handle extra prose or code fences
                m = re.search(r"\{[\s\S]*\}", raw_text)
                text = m.group(0) if m else raw_text
                data = json.loads(text)
                mapping = {
                    a.get("task_id"): a.get("technician_id")
                    for a in data.get("assignments", [])
                }

                # Capacity guard even for AI suggestions
                batch_counts: Dict[int, int] = {}
                for task in unassigned:
                    tech_id = mapping.get(task.id)
                    if tech_id:
                        tid = int(tech_id)
                        base = current_loads.get(tid, 0)
                        extra = batch_counts.get(tid, 0)
                        if base + extra < MAX_ACTIVE_TASKS_PER_TECH:
                            task.assigned_technician_id = tid
                            batch_counts[tid] = extra + 1
                            assigned_count += 1
                            log_msg(
                                log,
                                f"AI assigned task {task.id} to technician {tid} ({base+extra+1}/{MAX_ACTIVE_TASKS_PER_TECH})",
                            )

                if assigned_count > 0:
                    log_msg(log, f"AI successfully assigned {assigned_count} tasks")
                    db.commit()
                    return assigned_count

            except Exception as e:
                log_msg(
                    log,
                    f"AI assignment failed: {e}, falling back to deterministic assignment",
                )

        # Deterministic assignment (fallback or primary method)
        log_msg(log, "Using deterministic assignment...")

        # Track assignments in real-time to enforce capacity limits and uniqueness
        tech_assignments: Dict[int, int] = {}  # tech_id -> assignments in this run
        assigned_task_ids: set = set()  # Track assigned task IDs to ensure uniqueness

        for task in unassigned:
            if task.assigned_technician_id is not None or task.id in assigned_task_ids:
                continue  # Skip if already assigned or already processed

            vehicle = task.vehicle
            depot = vehicle.depot
            candidates: List[Technician] = techs_by_depot.get(depot, [])

            # Helper function to get available technicians with real-time counts and persisted loads
            def get_available_techs(tech_list: List[Technician]) -> List[Technician]:
                available = []
                for tech in tech_list:
                    base = current_loads.get(tech.id, 0)
                    extra = tech_assignments.get(tech.id, 0)
                    total = base + extra
                    if total < MAX_ACTIVE_TASKS_PER_TECH:
                        available.append((tech, total))
                # Sort by current total workload ascending (prefer freed capacity first)
                available.sort(key=lambda x: x[1])
                return [tech for tech, _ in available]

            # Try depot-specific technicians first (location proximity)
            depot_available = get_available_techs(candidates)
            chosen: Optional[Technician] = (
                depot_available[0] if depot_available else None
            )

            if chosen is not None:
                task.assigned_technician_id = chosen.id
                tech_assignments[chosen.id] = tech_assignments.get(chosen.id, 0) + 1
                assigned_task_ids.add(task.id)
                assigned_count += 1
                cur_total = current_loads.get(chosen.id, 0) + tech_assignments.get(
                    chosen.id, 0
                )
                log_msg(
                    log,
                    f"✅ Assigned task {task.id} ({vehicle.vehicle_id}) to {chosen.name} at same depot ({depot}) - {cur_total}/{MAX_ACTIVE_TASKS_PER_TECH}",
                )
            else:
                # If no depot-specific technicians available, try global (workload balancing)
                global_available = get_available_techs(techs)
                chosen = global_available[0] if global_available else None

                if chosen is not None:
                    task.assigned_technician_id = chosen.id
                    tech_assignments[chosen.id] = tech_assignments.get(chosen.id, 0) + 1
                    assigned_task_ids.add(task.id)
                    assigned_count += 1
                    cur_total = current_loads.get(chosen.id, 0) + tech_assignments.get(
                        chosen.id, 0
                    )
                    log_msg(
                        log,
                        f"⚠️ Assigned task {task.id} ({vehicle.vehicle_id}) to {chosen.name} at different depot ({chosen.depot} vs {depot}) - {cur_total}/{MAX_ACTIVE_TASKS_PER_TECH}",
                    )
                else:
                    log_msg(
                        log,
                        f"❌ Could not assign task {task.id} ({vehicle.vehicle_id}) - no available technicians",
                    )

        # If nothing was assigned, provide detailed feedback
        if assigned_count == 0 and unassigned:
            log_msg(log, "No tasks could be assigned. Possible reasons:")
            log_msg(
                log,
                f"  - All technicians have reached maximum capacity ({MAX_ACTIVE_TASKS_PER_TECH} active tasks)",
            )
            log_msg(log, f"  - No technicians available at required depots")
            log_msg(log, f"  - All technicians are at capacity")

            # Show current technician workloads
            for tech in techs:
                active_count = get_active_task_count(db, tech.id)
                capacity_left = MAX_ACTIVE_TASKS_PER_TECH - active_count
                log_msg(
                    log,
                    f"  - {tech.name} ({tech.depot}): {active_count}/{MAX_ACTIVE_TASKS_PER_TECH} tasks, {capacity_left} available",
                )

        log_msg(log, f"Total tasks assigned: {assigned_count}")
        db.commit()
        return assigned_count
    finally:
        db.close()


# ----------------------------
# Routes
# ----------------------------
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    db = SessionLocal()
    try:
        return db.query(User).get(uid)
    finally:
        db.close()


def login_required(view_func):
    def wrapper(*args, **kwargs):
        if not session.get("uid"):
            return redirect(url_for("login", next=request.path))
        return view_func(*args, **kwargs)

    wrapper.__name__ = view_func.__name__
    return wrapper


def role_required(role: str):
    def decorator(view_func):
        def wrapper(*args, **kwargs):
            uid = session.get("uid")
            if not uid:
                return redirect(url_for("login", next=request.path))
            db = SessionLocal()
            try:
                user = db.query(User).get(uid)
                if user is None or user.role != role:
                    flash("Unauthorized")
                    return redirect(url_for("login"))
            finally:
                db.close()
            return view_func(*args, **kwargs)

        wrapper.__name__ = view_func.__name__
        return wrapper

    return decorator


@app.route("/")
@login_required
def home_redirect():
    db = SessionLocal()
    try:
        user = db.query(User).get(session.get("uid"))
        if user and user.role == "technician":
            return redirect(url_for("technician_home"))
        return redirect(url_for("admin_dashboard"))
    finally:
        db.close()


@app.route("/admin")
@app.route("/admin/dashboard")
@role_required("admin")
def admin_dashboard():
    # No auto-generation or auto-assignment on dashboard load

    db = SessionLocal()
    try:
        today = date.today()
        overdue = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.due_date < today)
            .filter(MaintenanceTask.status != "completed")
            .order_by(MaintenanceTask.due_date.asc())
            .all()
        )

        # workload per technician
        technicians = db.query(Technician).all()
        workload = []
        for t in technicians:
            count_active = (
                db.query(MaintenanceTask)
                .filter(MaintenanceTask.assigned_technician_id == t.id)
                .filter(MaintenanceTask.status.in_(["pending", "in_progress"]))
                .count()
            )
            workload.append((t, count_active))

        completed = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "completed")
            .order_by(MaintenanceTask.completed_at.desc())
            .limit(10)
            .all()
        )

        pending_unassigned = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "pending")
            .filter(MaintenanceTask.assigned_technician_id.is_(None))
            .count()
        )

        # KPI metrics
        total_tasks = db.query(MaintenanceTask).count()
        total_completed = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "completed")
            .count()
        )
        total_in_progress = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "in_progress")
            .count()
        )
        total_pending = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "pending")
            .count()
        )

        # Upcoming next 7 days
        upcoming = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.due_date >= today)
            .filter(MaintenanceTask.due_date <= today + relativedelta(days=7))
            .order_by(MaintenanceTask.due_date.asc())
            .all()
        )

        # Chart data
        tech_labels = [t.name for t in technicians]
        tech_values = [c for (_, c) in workload]
        depots = ["Depot A", "Depot B", "Field Office"]
        depot_counts = [
            db.query(Vehicle).filter(Vehicle.depot == depot).count() for depot in depots
        ]

        return render_template(
            "dashboard.html",
            overdue=overdue,
            workload=workload,
            completed=completed,
            pending_unassigned=pending_unassigned,
            parts_catalog=PART_CATALOG,
            total_tasks=total_tasks,
            total_completed=total_completed,
            total_in_progress=total_in_progress,
            total_pending=total_pending,
            upcoming=upcoming,
            tech_labels=tech_labels,
            tech_values=tech_values,
            depot_labels=depots,
            depot_values=depot_counts,
            user_role="admin",
        )
    finally:
        db.close()


@app.route("/init-db", methods=["POST"])  # POST-only to avoid accidental resets
@role_required("admin")
def init_db_route():
    drop_all_tables()
    init_db_with_seed()
    flash("Database initialized and seeded.")
    return redirect(url_for("admin_settings"))


@app.route("/generate-tasks", methods=["POST"])
@role_required("admin")
def generate_tasks_route():
    logs: List[str] = []
    created = generate_tasks_for_next_month(logs)

    # Check if any tasks were actually created
    if created == 0:
        flash(
            "⚠️ No new tasks generated. Tasks already exist for the upcoming maintenance schedule.",
            "warning",
        )
    else:
        flash(f"✅ Successfully generated {created} new maintenance tasks.", "success")

    # Show only main logs (max 3)
    for m in logs[-3:]:
        flash(m, "info")

    return redirect(url_for("admin_dashboard"))


@app.route("/assign-tasks", methods=["POST"])
@role_required("admin")
def assign_tasks_route():
    logs: List[str] = []
    assigned = assign_tasks_smart(logs)

    if assigned == 0:
        flash(
            "ℹ️ No tasks were assigned. All tasks may already be assigned or no unassigned tasks exist.",
            "info",
        )
    else:
        flash(f"✅ Successfully assigned {assigned} tasks to technicians.", "success")

    # Show only main logs (max 3)
    for m in logs[-3:]:
        flash(m, "info")

    return redirect(url_for("admin_dashboard"))


@app.route("/assign-now", methods=["GET"])
@role_required("admin")
def assign_now_route():
    logs: List[str] = []
    assigned = assign_tasks_smart(logs)
    flash(f"Assigned {assigned} tasks to technicians.")
    for m in logs:
        flash(m)
    return redirect(url_for("admin_dashboard"))


# Technician seeding route removed; all sample technicians are defined in init_db_with_seed


@app.route("/topup-tasks", methods=["GET", "POST"])
@role_required("admin")
def topup_tasks_route():
    # Accept days from query or form, default to 90
    try:
        days_str = request.args.get("days") or request.form.get("days") or "90"
        days = max(1, int(days_str))
    except Exception:
        days = 90
    logs: List[str] = []
    ensure_upcoming_tasks_topup(days, logs)
    flash(f"Top-up complete: ensured tasks scheduled for next {days} days.")
    for m in logs:
        flash(m)
    return redirect(url_for("admin_dashboard"))


@app.route("/technician")
@role_required("technician")
def technician_home():
    # Redirect to own tasks
    db = SessionLocal()
    try:
        user = db.query(User).get(session.get("uid"))
        if user and user.technician_id:
            return redirect(url_for("technician_tasks", tech_id=user.technician_id))
        flash("Technician profile missing")
        return redirect(url_for("login"))
    finally:
        db.close()


@app.route("/technician/<int:tech_id>/tasks")
@role_required("technician")
def technician_tasks(tech_id: int):
    db = SessionLocal()
    try:
        user = db.query(User).get(session.get("uid"))
        if user is None or (
            user.role == "technician" and user.technician_id != tech_id
        ):
            flash("Unauthorized")
            return redirect(url_for("login"))
        tech = db.query(Technician).get(tech_id)
        if tech is None:
            flash("Technician not found")
            return redirect(url_for("login"))
        tasks = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.assigned_technician_id == tech_id)
            .order_by(MaintenanceTask.due_date.asc())
            .all()
        )
        return render_template(
            "technician_tasks.html",
            tech=tech,
            tasks=tasks,
            today=date.today(),
            user_role="technician",
        )
    finally:
        db.close()


def save_uploaded_file(file_storage, prefix: str) -> Optional[str]:
    if file_storage and file_storage.filename:
        filename = (
            f"{prefix}_{int(datetime.utcnow().timestamp())}_{file_storage.filename}"
        )
        path = os.path.join(UPLOAD_FOLDER, filename)
        file_storage.save(path)
        return filename
    return None


@app.route("/task/<int:task_id>/complete", methods=["GET", "POST"])
@role_required("technician")
def complete_task(task_id: int):
    db = SessionLocal()
    try:
        task = db.query(MaintenanceTask).get(task_id)
        if task is None:
            flash("Task not found")
            return redirect(url_for("technician_home"))

        if request.method == "POST":
            signature = request.form.get("signature", "").strip()
            notes = request.form.get("notes", "").strip()
            before_photo = request.files.get("before_photo")
            after_photo = request.files.get("after_photo")

            if not before_photo or not after_photo or not signature:
                flash("Before/After photos and signature are required.")
                return redirect(request.url)

            before_filename = save_uploaded_file(before_photo, f"before_task_{task.id}")
            after_filename = save_uploaded_file(after_photo, f"after_task_{task.id}")

            # parts processing
            selected_parts: List[str] = request.form.getlist("parts")
            # Quantities are sent as parts_qty_<index>
            for idx, part_name in enumerate(PART_CATALOG):
                if part_name in selected_parts:
                    qty_val = request.form.get(f"qty_{idx}", "0").strip()
                    try:
                        qty = int(qty_val)
                    except ValueError:
                        qty = 0
                    if qty > 0:
                        db.add(
                            TaskPart(task_id=task.id, part_name=part_name, quantity=qty)
                        )

            task.before_photo = before_filename
            task.after_photo = after_filename
            task.signature = signature
            task.notes = notes
            task.status = "completed"
            task.completed_at = datetime.utcnow()
            db.commit()
            flash("Task marked as completed.")
            return redirect(
                url_for("technician_tasks", tech_id=task.assigned_technician_id)
            )

        return render_template(
            "task_complete.html",
            task=task,
            parts_catalog=PART_CATALOG,
            user_role="technician",
        )
    finally:
        db.close()


@app.route("/uploads/<path:filename>")
def uploaded_file(filename: str):
    return send_from_directory(UPLOAD_FOLDER, filename)


# ----------------------------
# Auth routes
# ----------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.username == username).first()
            if user and check_password_hash(user.password_hash, password):
                session["uid"] = user.id
                if user.role == "technician":
                    return redirect(url_for("technician_home"))
                return redirect(url_for("admin_dashboard"))
            flash("Invalid credentials")
        finally:
            db.close()
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ----------------------------
# Admin navigation pages
# ----------------------------
@app.route("/admin/fleet")
@role_required("admin")
def admin_fleet():
    db = SessionLocal()
    try:
        vehicles = db.query(Vehicle).order_by(Vehicle.vehicle_id.asc()).all()
        return render_template("admin_fleet.html", vehicles=vehicles, user_role="admin")
    finally:
        db.close()


@app.route("/admin/fleet/add", methods=["POST"])
@role_required("admin")
def admin_add_vehicle():
    db = SessionLocal()
    try:
        v = Vehicle(
            vehicle_id=request.form.get("vehicle_id"),
            vehicle_type=request.form.get("vehicle_type"),
            depot=request.form.get("depot"),
            mileage=int(request.form.get("mileage")),
            last_service_date=datetime.strptime(
                request.form.get("last_service_date"), "%Y-%m-%d"
            ).date(),
            service_interval=request.form.get("service_interval"),
        )
        db.add(v)
        db.commit()
        flash("Vehicle added")
        return redirect(url_for("admin_fleet"))
    finally:
        db.close()


@app.route("/admin/fleet/<int:vehicle_id>/edit", methods=["GET", "POST"])
@role_required("admin")
def admin_edit_vehicle(vehicle_id: int):
    db = SessionLocal()
    try:
        v = db.query(Vehicle).get(vehicle_id)
        if v is None:
            flash("Vehicle not found")
            return redirect(url_for("admin_fleet"))
        if request.method == "POST":
            v.vehicle_id = request.form.get("vehicle_id")
            v.vehicle_type = request.form.get("vehicle_type")
            v.depot = request.form.get("depot")
            v.mileage = int(request.form.get("mileage"))
            v.last_service_date = datetime.strptime(
                request.form.get("last_service_date"), "%Y-%m-%d"
            ).date()
            v.service_interval = request.form.get("service_interval")
            db.commit()
            flash("Vehicle updated")
            return redirect(url_for("admin_fleet"))
        return render_template("admin_fleet_edit.html", v=v, user_role="admin")
    finally:
        db.close()


@app.route("/admin/fleet/<int:vehicle_id>/delete", methods=["POST"])
@role_required("admin")
def admin_delete_vehicle(vehicle_id: int):
    db = SessionLocal()
    try:
        v = db.query(Vehicle).get(vehicle_id)
        if v:
            db.delete(v)
            db.commit()
            flash("Vehicle deleted")
        return redirect(url_for("admin_fleet"))
    finally:
        db.close()


@app.route("/admin/task-generation")
@role_required("admin")
def admin_task_generation():
    db = SessionLocal()
    try:
        vehicles = db.query(Vehicle).all()
        preview = [
            (v, compute_upcoming_due_dates(v.last_service_date, v.service_interval, 30))
            for v in vehicles
        ]
        return render_template(
            "admin_task_generation.html", preview=preview, user_role="admin"
        )
    finally:
        db.close()


@app.route("/admin/settings")
@role_required("admin")
def admin_settings():
    return render_template("admin_settings.html", user_role="admin")


@app.route("/admin/task-assignments")
@role_required("admin")
def admin_task_assignments():
    db = SessionLocal()
    try:
        pending = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.status == "pending")
            .count()
        )
        assigned = (
            db.query(MaintenanceTask)
            .filter(MaintenanceTask.assigned_technician_id.isnot(None))
            .count()
        )
        techs = db.query(Technician).all()
        workload = []
        active_techs = 0
        available_capacity = 0
        for t in techs:
            active = (
                db.query(MaintenanceTask)
                .filter(MaintenanceTask.assigned_technician_id == t.id)
                .filter(MaintenanceTask.status.in_(["pending", "in_progress"]))
                .count()
            )
            workload.append((t, active))
            if active > 0:
                active_techs += 1
            capacity_left = max(0, MAX_ACTIVE_TASKS_PER_TECH - active)
            available_capacity += capacity_left
        stats = {
            "pending": pending,
            "assigned": assigned,
            "active_techs": active_techs,
            "available_capacity": available_capacity,
        }
        return render_template(
            "admin_task_assignments.html",
            stats=stats,
            workload=workload,
            user_role="admin",
        )
    finally:
        db.close()


# ----------------------------
# Entry
# ----------------------------
if __name__ == "__main__":
    init_db_with_seed()
    # Do NOT auto-start scheduler in dev to avoid unintended generation/assignment on startup
    # If needed in production, call start_scheduler() explicitly with an env flag.

    app.run(host="0.0.0.0", port=5000, debug=True)
