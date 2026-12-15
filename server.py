import json
import os
import sqlite3
import threading
import urllib.request
import base64
import csv
import hashlib
import hmac
import io
import re
import secrets
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from http.cookies import SimpleCookie
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = Path(os.getenv("DATABASE_PATH", str(ROOT / "vehicle_assignments.db")))
DB_LOCK = threading.Lock()
PORT = int(os.getenv("PORT", "8080"))
APP_TIMEZONE = ZoneInfo("America/New_York")
COOKIE_SECRET = os.getenv("COOKIE_SECRET", "").strip() or secrets.token_hex(32)
MANAGER_PASSWORD = os.getenv("MANAGER_PASSWORD", "").strip()
TEAM_PASSWORD = os.getenv("TEAM_PASSWORD", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
PROGRAMS = {
    "DT REEV SFFB", "WS REEV SFFB", "DT REEV", "WS REEV",
    "DT ICE", "DT ICE FFB", "DT TRX", "DT F16", "HDCC",
}

SEED_MEMBERS = [
    (1, "Dheeraj Adabala", "FREC"), (2, "Elias Saleh", "FREC"),
    (3, "Farhan Naeem", "FREC"), (4, "Joseph Girimonte", "FREC"),
    (5, "Monisha Lanka", "FREC"), (6, "Narendra Reddy", "FREC"),
    (7, "Rishika Kumar", "FREC"), (8, "Sameer Mohammed", "FREC"),
    (9, "Syed Ahmed", "FREC"), (10, "Vipul Prajapati", "FREC"),
]


def connect():
    if USE_POSTGRES:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("PostgreSQL requires: pip install -r requirements.txt") from exc
        # Supabase's transaction pooler uses PgBouncer. Named prepared
        # statements can collide when pooled server connections are reused.
        return psycopg.connect(
            DATABASE_URL,
            row_factory=dict_row,
            prepare_threshold=None,
        )
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    return db


def init_db():
    if not USE_POSTGRES:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        schema = """
        CREATE TABLE IF NOT EXISTS members (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, location TEXT NOT NULL,
          available_today INTEGER NOT NULL DEFAULT 1,
          is_active INTEGER NOT NULL DEFAULT 1,
          current_load INTEGER NOT NULL DEFAULT 0,
          overall_load INTEGER NOT NULL DEFAULT 0,
          manual_count INTEGER NOT NULL DEFAULT 0,
          auto_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS vehicles (
          id {vehicle_id}, vin TEXT NOT NULL,
          program TEXT NOT NULL, location TEXT NOT NULL, comments TEXT DEFAULT '',
          status TEXT NOT NULL DEFAULT 'Queued', assigned_to INTEGER,
          assignment_type TEXT, assigned_at TEXT, completed_at TEXT,
          previous_assignee INTEGER, reassignment_reason TEXT,
          hold_reason TEXT, held_at TEXT, cancellation_reason TEXT, cancelled_at TEXT,
          ticket_assigned INTEGER NOT NULL DEFAULT 0, ticket_assigned_at TEXT,
          audit_sent INTEGER NOT NULL DEFAULT 0, audit_spot TEXT, audit_sent_at TEXT,
          completion_notice_status TEXT, completion_notice_target TEXT,
          completion_notice_error TEXT,
          FOREIGN KEY(assigned_to) REFERENCES members(id),
          FOREIGN KEY(previous_assignee) REFERENCES members(id)
        );
        CREATE TABLE IF NOT EXISTS events (
          id {event_id}, vehicle_id INTEGER NOT NULL,
          event_type TEXT NOT NULL, member_id INTEGER, details TEXT,
          created_at TEXT NOT NULL,
          FOREIGN KEY(vehicle_id) REFERENCES vehicles(id),
          FOREIGN KEY(member_id) REFERENCES members(id)
        );
        CREATE TABLE IF NOT EXISTS monthly_archives (
          period TEXT NOT NULL, member_id INTEGER NOT NULL,
          overall_load INTEGER NOT NULL, manual_count INTEGER NOT NULL,
          auto_count INTEGER NOT NULL, exported_at TEXT NOT NULL,
          PRIMARY KEY(period, member_id),
          FOREIGN KEY(member_id) REFERENCES members(id)
        );
        """.format(
            vehicle_id="SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT",
            event_id="SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT",
        )
        if USE_POSTGRES:
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            # Earlier versions treated VIN as unique. A vehicle can return for
            # another work assignment, so remove that legacy restriction.
            db.execute("ALTER TABLE vehicles DROP CONSTRAINT IF EXISTS vehicles_vin_key")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS hold_reason TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS held_at TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS cancellation_reason TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS cancelled_at TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS ticket_assigned INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS ticket_assigned_at TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS audit_sent INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS audit_spot TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS audit_sent_at TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS completion_notice_status TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS completion_notice_target TEXT")
            db.execute("ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS completion_notice_error TEXT")
            db.execute("ALTER TABLE members ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1")
            for member in SEED_MEMBERS:
                db.execute(
                    "INSERT INTO members(id,name,location) VALUES(%s,%s,%s) ON CONFLICT (id) DO NOTHING",
                    member,
                )
            db.execute("UPDATE members SET is_active=0,available_today=0 WHERE id=1 AND name='Dheeraj Adabala'")
        else:
            db.executescript(schema)
            if "is_active" not in {row["name"] for row in db.execute("PRAGMA table_info(members)")}:
                db.execute("ALTER TABLE members ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
            vehicle_columns = {row["name"] for row in db.execute("PRAGMA table_info(vehicles)")}
            if "hold_reason" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN hold_reason TEXT")
            if "held_at" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN held_at TEXT")
            if "cancellation_reason" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN cancellation_reason TEXT")
            if "cancelled_at" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN cancelled_at TEXT")
            if "ticket_assigned" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN ticket_assigned INTEGER NOT NULL DEFAULT 0")
            if "ticket_assigned_at" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN ticket_assigned_at TEXT")
            if "audit_sent" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN audit_sent INTEGER NOT NULL DEFAULT 0")
            if "audit_spot" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN audit_spot TEXT")
            if "audit_sent_at" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN audit_sent_at TEXT")
            if "completion_notice_status" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN completion_notice_status TEXT")
            if "completion_notice_target" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN completion_notice_target TEXT")
            if "completion_notice_error" not in vehicle_columns:
                db.execute("ALTER TABLE vehicles ADD COLUMN completion_notice_error TEXT")
            db.executemany(
                "INSERT OR IGNORE INTO members(id,name,location) VALUES(?,?,?)", SEED_MEMBERS
            )
            db.execute("UPDATE members SET is_active=0,available_today=0 WHERE id=1 AND name='Dheeraj Adabala'")


def sql(query):
    """Translate SQLite placeholders for PostgreSQL while keeping queries readable."""
    return query.replace("?", "%s") if USE_POSTGRES else query


def execute(db, query, args=()):
    return db.execute(sql(query), args)


def begin_write(db):
    if not USE_POSTGRES:
        db.execute("BEGIN IMMEDIATE")


def recalculate_member_load(db, member_id):
    execute(db, """
      UPDATE members SET current_load=(
        SELECT COUNT(*) FROM vehicles
        WHERE vehicles.assigned_to=members.id AND vehicles.status='Assigned'
      ) WHERE id=?
    """, (member_id,))


def assign_oldest_waiting(db, member_id):
    """Assign the oldest queue item to the lowest-load eligible teammate."""
    member_lock = " FOR UPDATE SKIP LOCKED" if USE_POSTGRES else ""
    member = execute(
        db,
        "SELECT * FROM members WHERE is_active=1 AND available_today=1 AND current_load=0 "
        "ORDER BY overall_load, id LIMIT 1" + member_lock,
    ).fetchone()
    if not member:
        return None
    vehicle_lock = " FOR UPDATE SKIP LOCKED" if USE_POSTGRES else ""
    vehicle = execute(
        db,
        "SELECT * FROM vehicles WHERE status='Queued' ORDER BY id LIMIT 1" + vehicle_lock,
    ).fetchone()
    if not vehicle:
        return None
    member_id = member["id"]
    stamp = now_iso()
    updated = execute(
        db,
        "UPDATE vehicles SET status='Assigned',assigned_to=?,assignment_type='Auto',assigned_at=? "
        "WHERE id=? AND status='Queued'",
        (member_id, stamp, vehicle["id"]),
    ).rowcount
    if updated != 1:
        return None
    execute(
        db,
        "UPDATE members SET current_load=current_load+1,overall_load=overall_load+1,"
        "auto_count=auto_count+1 WHERE id=?",
        (member_id,),
    )
    execute(
        db,
        "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
        (vehicle["id"], "Assigned", member_id, "Auto from queue", stamp),
    )
    return dict(vehicle), dict(member)


def resume_oldest_held(db, member_id):
    """Resume this teammate's oldest ready vehicle before taking new queue work."""
    member_lock = " FOR UPDATE" if USE_POSTGRES else ""
    member = execute(
        db,
        "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + member_lock,
        (member_id,),
    ).fetchone()
    if not member:
        return None
    vehicle_lock = " FOR UPDATE SKIP LOCKED" if USE_POSTGRES else ""
    vehicle = execute(
        db,
        "SELECT * FROM vehicles WHERE assigned_to=? AND status='Ready' "
        "ORDER BY held_at,id LIMIT 1" + vehicle_lock,
        (member_id,),
    ).fetchone()
    if not vehicle:
        return None
    stamp = now_iso()
    updated = execute(
        db,
        "UPDATE vehicles SET status='Assigned' WHERE id=? AND status='Ready'",
        (vehicle["id"],),
    ).rowcount
    if updated != 1:
        return None
    recalculate_member_load(db, member_id)
    execute(
        db,
        "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
        (vehicle["id"], "Resumed", member_id, vehicle["hold_reason"], stamp),
    )
    result = dict(vehicle)
    result["status"] = "Assigned"
    return result, dict(member)


def rows(db, sql, args=()):
    return [dict(row) for row in execute(db, sql, args).fetchall()]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def same_day_vehicle_matches(db, vin, program, location, day):
    candidates = rows(db, """
      SELECT v.id,v.vin,v.program,v.location,v.status,v.assigned_at,m.name assigned_name,
             COALESCE(v.assigned_at,(SELECT MIN(e.created_at) FROM events e WHERE e.vehicle_id=v.id)) activity_at
      FROM vehicles v LEFT JOIN members m ON m.id=v.assigned_to
      WHERE UPPER(v.vin)=? AND v.program=? AND UPPER(v.location)=?
    """, (vin.upper(), program, location.upper()))
    matches = []
    for candidate in candidates:
        stamp = candidate.get("activity_at")
        if not stamp:
            continue
        try:
            parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed.astimezone(APP_TIMEZONE).date().isoformat() == day:
                matches.append(candidate)
        except ValueError:
            continue
    return matches


def notify_teams(vehicle, member, assignment_type):
    url = os.getenv("TEAMS_WEBHOOK_URL", "").strip()
    if not url:
        return False
    notification_title = "Vehicle assigned"
    reassigned = assignment_type == "Reassigned"
    completed = assignment_type == "Completed"
    held = assignment_type == "On Hold"
    resumed = assignment_type == "Resumed"
    cancelled = assignment_type == "Cancelled"
    vehicle_cancelled = assignment_type == "Vehicle Cancelled"
    corrected = assignment_type == "Corrected"
    assignee_corrected = assignment_type == "Assignee Corrected"
    external = assignment_type == "External"
    ticket_assigned = assignment_type == "Ticket Assigned"
    if external:
        notification_title = "External Work Recorded"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Status", "value": vehicle.get("status") or "Assigned"},
            {"title": "Comments", "value": vehicle.get("comments") or "—"},
        ]
    elif ticket_assigned:
        notification_title = "Ticket Assigned"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Status", "value": vehicle.get("status") or "Assigned"},
        ]
    elif corrected or assignee_corrected:
        notification_title = "Assignment Corrected" if assignee_corrected else "Vehicle Details Corrected"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Comments", "value": vehicle.get("comments") or "—"},
        ]
        if assignee_corrected:
            facts.insert(2, {"title": "Previous Engineer", "value": vehicle.get("previous_name") or "—"})
    elif vehicle_cancelled:
        notification_title = "Vehicle Cancelled"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Reason", "value": vehicle.get("cancellation_reason") or "—"},
        ]
    elif cancelled:
        notification_title = "Assignment Cancelled"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Reason", "value": "Manager correction"},
        ]
    elif held:
        notification_title = "Vehicle On Hold"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Reason", "value": vehicle.get("hold_reason") or "—"},
            {"title": "Location", "value": vehicle["location"]},
        ]
    elif resumed:
        notification_title = "Vehicle Resumed"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
        ]
    elif completed:
        notification_title = "✅ Vehicle Completed"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Engineer", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Comments", "value": vehicle.get("comments") or "—"},
        ]
    elif reassigned:
        notification_title = "🔁 Vehicle Reassigned"
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "New Engineer", "value": member["name"]},
            {"title": "Previous Engineer", "value": vehicle.get("previous_name") or "—"},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Reason", "value": vehicle.get("reassignment_reason") or "—"},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Comments", "value": vehicle.get("comments") or "—"},
        ]
    else:
        facts = [
            {"title": "VIN", "value": vehicle["vin"]},
            {"title": "Assigned to", "value": member["name"]},
            {"title": "Program", "value": vehicle["program"]},
            {"title": "Location", "value": vehicle["location"]},
            {"title": "Comments", "value": vehicle.get("comments") or "—"},
        ]
    body = [
        {"type": "TextBlock", "text": notification_title, "weight": "Bolder", "size": "Medium"},
    ]
    if ticket_assigned:
        assignee_name = str(member.get("name") or "Engineer").strip()
        mention_text = f"<at>{assignee_name}</at>"
        body.append({
            "type": "TextBlock",
            "text": f"{mention_text} you got assigned ticket for VIN {vehicle['vin']}",
            "wrap": True,
            "weight": "Bolder",
            "color": "Accent",
            "msteams": {
                "entities": [{
                    "type": "mention",
                    "text": mention_text,
                    "mentioned": {
                        "id": str(member.get("id") or assignee_name),
                        "name": assignee_name,
                    },
                }]
            },
        })
    else:
        body.append({"type": "FactSet", "facts": facts})
    payload = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4",
                "body": body,
            }
        }]
    }
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return 200 <= response.status < 300
    except Exception as exc:
        print(f"Teams notification failed: {exc}")
        return False


def safe_notify_teams(vehicle, member, assignment_type):
    """A notification failure must never fail or roll back vehicle work."""
    try:
        return notify_teams(vehicle, member, assignment_type)
    except Exception as exc:
        print(f"Teams notification template failed: {exc}")
        return False


def notify_audit_teams(vehicle, member, spot):
    url = os.getenv("AUDIT_TEAMS_WEBHOOK_URL", "").strip()
    if not url:
        return False
    message = (f"{member['name']} has finished working on {vehicle['program']} "
               f"VIN {vehicle['vin']} and is now ready for Audit!")
    payload = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4",
                "body": [
                    {"type": "TextBlock", "text": "Audit Notification!", "weight": "Bolder", "size": "Medium"},
                    {"type": "TextBlock", "text": message, "wrap": True},
                    {"type": "FactSet", "facts": [
                        {"title": "Spot", "value": spot},
                        {"title": "Location", "value": vehicle["location"]},
                    ]},
                ],
            },
        }],
    }
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return 200 <= response.status < 300
    except Exception as exc:
        print(f"Audit Teams notification failed: {exc}")
        return False


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        path = urlparse(self.path).path
        if path.endswith((".html", ".js", ".css")):
            self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()

    def redirect_login(self, destination):
        self.send_response(302)
        self.send_header("Location", f"/login?next={destination}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def serve_static(self, target):
        self.path = target
        return super().do_GET()

    def role(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        value = cookie.get("vehicle_session")
        if not value or "." not in value.value:
            return None
        role, signature = value.value.split(".", 1)
        expected = hmac.new(COOKIE_SECRET.encode(), role.encode(), hashlib.sha256).hexdigest()
        return role if role in ("manager", "team", "admin") and hmac.compare_digest(signature, expected) else None

    def require_role(self, *allowed):
        if self.role() not in allowed:
            self.send_json({"error": "Please sign in to continue."}, 401)
            return False
        return True

    def session_cookie(self, role):
        signature = hmac.new(COOKIE_SECRET.encode(), role.encode(), hashlib.sha256).hexdigest()
        secure = "; Secure" if os.getenv("RENDER") else ""
        return f"vehicle_session={role}.{signature}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200{secure}"

    def send_json(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        path = urlparse(self.path).path
        history_match = re.fullmatch(r"/api/vehicles/(\d+)/history", path)
        if history_match:
            if not self.require_role("manager", "admin"):
                return
            return self.vehicle_history(int(history_match.group(1)))
        if path == "/api/admin/export":
            if not self.require_role("admin"):
                return
            return self.export_month_csv()
        if path == "/api/reports/assignment-load":
            if not self.require_role("manager"):
                return
            return self.report_assignment_load()
        if path == "/api/state":
            if not self.require_role("manager", "team", "admin"):
                return
            with connect() as db:
                members = rows(db, "SELECT * FROM members ORDER BY name")
                vehicles = rows(db, """
                  SELECT v.*, m.name assigned_name, p.name previous_name
                  FROM vehicles v LEFT JOIN members m ON m.id=v.assigned_to
                  LEFT JOIN members p ON p.id=v.previous_assignee
                  ORDER BY CASE v.status WHEN 'Upcoming' THEN 0 WHEN 'Assigned' THEN 1 WHEN 'Ready' THEN 2 WHEN 'On Hold' THEN 3 WHEN 'Queued' THEN 4 ELSE 5 END,
                           COALESCE(v.assigned_at, v.completed_at, '') DESC, v.id DESC
                """)
            return self.send_json({"members": members, "vehicles": vehicles,
                                   "teamsConfigured": bool(os.getenv("TEAMS_WEBHOOK_URL")),
                                   "auditTeamsConfigured": bool(os.getenv("AUDIT_TEAMS_WEBHOOK_URL")),
                                   "role": self.role()})
        if path == "/api/session":
            return self.send_json({"role": self.role()})
        if path in ("/login", "/login.html"):
            return self.serve_static("/login.html")
        if path in (
            "/styles.css", "/app.js",
            "/assets/vona-logo.png", "/assets/rob-caudill-logo.png",
            "/assets/dashboard-background.png",
        ):
            return self.serve_static(path)
        if path in ("/reports", "/reports.html"):
            if self.role() != "manager":
                return self.redirect_login("manager")
            return self.serve_static("/reports.html")
        if path in ("/manager", "/manager.html"):
            if self.role() != "manager":
                return self.redirect_login("manager")
            return self.serve_static("/manager.html")
        if path in ("/team", "/team.html"):
            if self.role() != "team":
                return self.redirect_login("team")
            return self.serve_static("/team.html")
        if path in ("/admin", "/admin.html"):
            if self.role() != "admin":
                return self.redirect_login("admin")
            return self.serve_static("/admin.html")
        if path == "/":
            destination = self.role()
            if destination not in ("manager", "team", "admin"):
                return self.redirect_login("team")
            self.send_response(302)
            self.send_header("Location", f"/{destination}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        # Never expose source code, the local database, Git metadata, or other files.
        self.send_error(404, "Not found")

    def do_POST(self):
        try:
            data = self.read_json()
            path = urlparse(self.path).path
            if path == "/api/login":
                return self.login(data)
            if path == "/api/logout":
                self.send_response(200)
                self.send_header("Set-Cookie", "vehicle_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
                self.send_header("Content-Type", "application/json")
                self.end_headers(); self.wfile.write(b'{"ok":true}'); return
            if path == "/api/admin/reset-counts":
                if not self.require_role("admin"): return
                return self.reset_monthly_counts(data)
            if path == "/api/admin/recalculate-loads":
                if not self.require_role("admin"): return
                return self.recalculate_current_loads()
            if path.startswith("/api/admin/members/") and path.endswith("/counts"):
                if not self.require_role("admin"): return
                return self.correct_member_counts(int(path.split("/")[4]), data)
            if path.startswith("/api/admin/vehicles/") and path.endswith("/notify"):
                if not self.require_role("admin"): return
                return self.resend_assignment_notification(int(path.split("/")[4]))
            if path.startswith("/api/admin/vehicles/") and path.endswith("/retry-completion"):
                if not self.require_role("admin"): return
                return self.retry_completion_notification(int(path.split("/")[4]))
            if path.startswith("/api/admin/vehicles/") and path.endswith("/resend-completion"):
                if not self.require_role("admin"): return
                return self.resend_completion_notification(int(path.split("/")[4]), data)
            if path.startswith("/api/admin/vehicles/") and path.endswith("/delete"):
                if not self.require_role("admin"): return
                return self.delete_duplicate_vehicle(int(path.split("/")[4]))
            if path == "/api/vehicles":
                if not self.require_role("manager"): return
                return self.create_vehicle(data)
            if path == "/api/vehicles/external":
                if not self.require_role("manager"): return
                return self.create_external_work(data)
            if path == "/api/vehicles/upcoming":
                if not self.require_role("manager"): return
                return self.create_upcoming_vehicle(data)
            if path.startswith("/api/vehicles/") and path.endswith("/assign"):
                if not self.require_role("manager"): return
                return self.assign_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/edit"):
                if not self.require_role("manager"): return
                return self.edit_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/cancel-assignment"):
                if not self.require_role("manager"): return
                return self.cancel_assignment(int(path.split("/")[3]))
            if path.startswith("/api/vehicles/") and path.endswith("/cancel-vehicle"):
                if not self.require_role("manager"): return
                return self.cancel_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/assign-ticket"):
                if not self.require_role("manager"): return
                return self.assign_ticket(int(path.split("/")[3]))
            if path.startswith("/api/vehicles/") and path.endswith("/arrive"):
                if not self.require_role("manager"): return
                return self.activate_upcoming_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/send-audit"):
                if not self.require_role("manager"): return
                return self.send_vehicle_for_audit(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/complete"):
                if not self.require_role("team", "manager"): return
                return self.complete_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/hold"):
                if not self.require_role("team", "manager"): return
                return self.hold_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/vehicles/") and path.endswith("/resume"):
                if not self.require_role("team", "manager"): return
                return self.resume_vehicle(int(path.split("/")[3]))
            if path.startswith("/api/vehicles/") and path.endswith("/reassign"):
                if not self.require_role("manager"): return
                return self.reassign_vehicle(int(path.split("/")[3]), data)
            if path.startswith("/api/members/") and path.endswith("/availability"):
                if not self.require_role("team", "manager"): return
                return self.set_availability(int(path.split("/")[3]), data)
            self.send_json({"error": "Not found"}, 404)
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            self.send_json({"error": f"Invalid request: {exc}"}, 400)
        except sqlite3.IntegrityError as exc:
            self.send_json({"error": "The submitted data conflicts with an existing record."}, 409)
        except Exception as exc:
            print(exc)
            self.send_json({"error": "The operation could not be completed."}, 500)

    def login(self, data):
        requested = str(data.get("role", "team"))
        supplied = str(data.get("password", ""))
        configured = {
            "manager": MANAGER_PASSWORD,
            "team": TEAM_PASSWORD,
            "admin": ADMIN_PASSWORD,
        }.get(requested, "")
        if not configured:
            return self.send_json({"error": f"The {requested} password has not been configured."}, 503)
        if not hmac.compare_digest(supplied, configured):
            return self.send_json({"error": "Incorrect password."}, 401)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", self.session_cookie(requested))
        self.end_headers()
        self.wfile.write(body)

    def requested_month(self, data=None):
        if data is None:
            query = parse_qs(urlparse(self.path).query)
            value = query.get("month", [""])[0]
        else:
            value = str(data.get("month", ""))
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
            raise ValueError("Month must use YYYY-MM format.")
        return value

    def reject_same_day_duplicate(self, db, data, vin, program, location, entry_day=None):
        if data.get("allowDuplicate"):
            return False
        day = str(entry_day or data.get("entryDate") or datetime.now(APP_TIMEZONE).date().isoformat())
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            day = datetime.now(APP_TIMEZONE).date().isoformat()
        matches = same_day_vehicle_matches(db, vin, program, location, day)
        if not matches:
            return False
        self.send_json({
            "error": f"VIN {vin} already has a {program} entry at {location} on {day}.",
            "possibleDuplicate": True,
            "existing": [{"id": row["id"], "status": row["status"],
                          "engineer": row.get("assigned_name"), "assignedAt": row.get("assigned_at")}
                         for row in matches],
        }, 409)
        return True

    def export_month_csv(self):
        month = self.requested_month()
        with connect() as db:
            report_rows = rows(db, """
              SELECT e.created_at, e.event_type, v.vin, v.program, v.location,
                     m.name teammate, COALESCE(v.assignment_type,'') assignment_type,
                     COALESCE(e.details,'') details
              FROM events e JOIN vehicles v ON v.id=e.vehicle_id
              LEFT JOIN members m ON m.id=e.member_id
              WHERE e.created_at LIKE ? AND e.event_type IN
                    ('Upcoming Added','Vehicle Arrived','Assigned','Reassigned','On Hold','Ready',
                     'Resumed','Completed','Ticket Assigned','Sent for Audit',
                     'Corrected','Assignee Corrected','Assignment Cancelled','Vehicle Cancelled')
              ORDER BY e.created_at, e.id
            """, (month + "%",))
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["Date (UTC)", "Event", "VIN", "Program", "Location",
                         "Teammate", "Assignment Type", "Details"])
        for row in report_rows:
            writer.writerow([row["created_at"], row["event_type"], row["vin"],
                             row["program"], row["location"], row["teammate"] or "",
                             row["assignment_type"], row["details"]])
        body = output.getvalue().encode("utf-8-sig")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="vehicle-assignments-{month}.csv"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def report_assignment_load(self):
        month = self.requested_month()
        with connect() as db:
            archived = rows(db, """
              SELECT m.id,m.name,a.overall_load,a.auto_count,a.manual_count
              FROM members m LEFT JOIN monthly_archives a
                ON a.member_id=m.id AND a.period=?
              ORDER BY m.name
            """, (month,))
            has_archive = any(row["overall_load"] is not None for row in archived)
            if has_archive:
                report_rows = archived
                source = "archive"
            else:
                current_month = datetime.now(timezone.utc).strftime("%Y-%m")
                if month == current_month:
                    report_rows = rows(db, """
                      SELECT id,name,overall_load,auto_count,manual_count
                      FROM members ORDER BY name
                    """)
                    source = "current"
                else:
                    report_rows = rows(db, """
                      SELECT m.id,m.name,
                        SUM(CASE WHEN e.event_type IN ('Assigned','Reassigned') THEN 1 ELSE 0 END) overall_load,
                        SUM(CASE WHEN e.event_type='Assigned' AND LOWER(COALESCE(e.details,'')) NOT LIKE 'manual%' AND LOWER(COALESCE(e.details,''))!='external' THEN 1 ELSE 0 END) auto_count,
                        SUM(CASE WHEN e.event_type='Reassigned' OR (e.event_type='Assigned' AND LOWER(COALESCE(e.details,'')) LIKE 'manual%') THEN 1 ELSE 0 END) manual_count
                      FROM members m LEFT JOIN events e ON e.member_id=m.id AND e.created_at LIKE ?
                        AND e.event_type IN ('Assigned','Reassigned')
                        AND NOT EXISTS (
                          SELECT 1 FROM events later
                          WHERE later.vehicle_id=e.vehicle_id
                            AND later.event_type IN ('Assigned','Reassigned','Assignee Corrected')
                            AND (later.created_at>e.created_at OR (later.created_at=e.created_at AND later.id>e.id))
                        )
                      GROUP BY m.id,m.name ORDER BY m.name
                    """, (month + "%",))
                    source = "history"
        result = []
        for row in report_rows:
            total = int(row["overall_load"] or 0)
            auto = int(row["auto_count"] or 0)
            manual = int(row["manual_count"] or 0)
            result.append({"id": row["id"], "name": row["name"], "total": total,
                           "auto": auto, "manual": manual,
                           "external": max(0, total - auto - manual)})
        self.send_json({"month": month, "source": source, "members": result})

    def vehicle_history(self, vehicle_id):
        with connect() as db:
            vehicle = execute(db, "SELECT vin FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle entry not found."}, 404)
            history = rows(db, """
              SELECT e.event_type,e.details,e.created_at,e.member_id,m.name member_name
              FROM events e LEFT JOIN members m ON m.id=e.member_id
              WHERE e.vehicle_id=? ORDER BY e.created_at,e.id
            """, (vehicle_id,))
        previous_engineer = None
        result = []
        for event in history:
            item = dict(event)
            if event["event_type"] in ("Assigned", "Reassigned", "Assignee Corrected"):
                item["previous_engineer"] = previous_engineer if event["event_type"] != "Assigned" else None
                previous_engineer = event["member_name"] or previous_engineer
            result.append(item)
        self.send_json({"vin": vehicle["vin"], "history": result})

    def reset_monthly_counts(self, data):
        month = self.requested_month(data)
        stamp = now_iso()
        with DB_LOCK, connect() as db:
            begin_write(db)
            existing = execute(db, "SELECT 1 FROM monthly_archives WHERE period=? LIMIT 1", (month,)).fetchone()
            if existing:
                return self.send_json({"error": f"Counts for {month} were already archived and reset."}, 409)
            members = rows(db, "SELECT id,overall_load,manual_count,auto_count FROM members")
            for member in members:
                execute(db, """
                  INSERT INTO monthly_archives(period,member_id,overall_load,manual_count,auto_count,exported_at)
                  VALUES(?,?,?,?,?,?)
                """, (month, member["id"], member["overall_load"], member["manual_count"],
                      member["auto_count"], stamp))
            execute(db, "UPDATE members SET overall_load=0,manual_count=0,auto_count=0")
        self.send_json({"ok": True, "membersArchived": len(members), "period": month})

    def correct_member_counts(self, member_id, data):
        auto_count = int(data.get("autoCount", 0))
        manual_count = int(data.get("manualCount", 0))
        external_count = int(data.get("externalCount", 0))
        if auto_count < 0 or manual_count < 0 or external_count < 0:
            return self.send_json({"error": "Counts cannot be negative."}, 400)
        total = auto_count + manual_count + external_count
        with DB_LOCK, connect() as db:
            updated = execute(
                db,
                "UPDATE members SET auto_count=?,manual_count=?,overall_load=? WHERE id=?",
                (auto_count, manual_count, total, member_id),
            ).rowcount
            if updated != 1:
                return self.send_json({"error": "Teammate not found."}, 404)
        self.send_json({"ok": True, "overallLoad": total})

    def recalculate_current_loads(self):
        with DB_LOCK, connect() as db:
            begin_write(db)
            execute(db, """
              UPDATE members SET current_load=(
                SELECT COUNT(*) FROM vehicles
                WHERE vehicles.assigned_to=members.id AND vehicles.status='Assigned'
              )
            """)
        self.send_json({"ok": True})

    def resend_assignment_notification(self, vehicle_id):
        with connect() as db:
            vehicle = execute(db, """
              SELECT v.*, m.name assigned_name
              FROM vehicles v JOIN members m ON m.id=v.assigned_to
              WHERE v.id=? AND v.status='Assigned'
            """, (vehicle_id,)).fetchone()
        if not vehicle:
            return self.send_json({"error": "Only an active assigned vehicle can be notified."}, 409)
        vehicle_data = dict(vehicle)
        sent = safe_notify_teams(vehicle_data, {"name": vehicle_data["assigned_name"]},
                                 vehicle_data.get("assignment_type") or "Auto")
        if not sent:
            return self.send_json({"error": "Teams did not accept the notification. Check the webhook and Render logs."}, 502)
        self.send_json({"ok": True, "vin": vehicle_data["vin"],
                        "assignedTo": vehicle_data["assigned_name"]})

    def _send_completion_notification(self, vehicle_id, failed_only=False,
                                      target_override=None, audit_spot_override=None):
        with connect() as db:
            vehicle = execute(db, """
              SELECT v.*, m.name assigned_name
              FROM vehicles v LEFT JOIN members m ON m.id=v.assigned_to
              WHERE v.id=? AND v.status='Completed'
            """, (vehicle_id,)).fetchone()
        if not vehicle:
            return self.send_json({"error": "Completed vehicle not found."}, 404)
        if failed_only and vehicle["completion_notice_status"] != "Failed":
            return self.send_json({"error": "No failed completion notification was found."}, 409)
        vehicle_data = dict(vehicle)
        target = target_override or vehicle_data.get("completion_notice_target") or "Main"
        error = None
        if target == "Audit":
            spot = str(audit_spot_override or vehicle_data.get("audit_spot") or "").strip()
            if not spot:
                sent, error = False, "The audit spot number is missing."
            else:
                sent = notify_audit_teams(
                    vehicle_data, {"name": vehicle_data.get("assigned_name") or "Unknown"}, spot
                )
                if not sent:
                    error = "Audit Teams did not accept the notification. Check the audit webhook."
        else:
            sent = safe_notify_teams(
                vehicle_data, {"name": vehicle_data.get("assigned_name") or "Unknown"}, "Completed"
            )
            if not sent:
                error = "Teams did not accept the completion notification."
        with DB_LOCK, connect() as db:
            execute(db, """
              UPDATE vehicles SET completion_notice_status=?,completion_notice_target=?,
                completion_notice_error=?,audit_spot=CASE WHEN ?='Audit' THEN ? ELSE audit_spot END
              WHERE id=?
            """, ("Sent" if sent else "Failed", target, None if sent else error,
                  target, spot if target == "Audit" else None, vehicle_id))
            if sent and target == "Audit":
                stamp = now_iso()
                execute(db, "UPDATE vehicles SET audit_sent=1,audit_sent_at=? WHERE id=?",
                        (stamp, vehicle_id))
                if not vehicle_data.get("audit_sent"):
                    execute(db, """
                      INSERT INTO events(vehicle_id,event_type,member_id,details,created_at)
                      VALUES(?,?,?,?,?)
                    """, (vehicle_id, "Sent for Audit", vehicle_data.get("assigned_to"),
                          f"Spot {spot}", stamp))
        if not sent:
            return self.send_json({"error": error or "Teams notification failed."}, 502)
        self.send_json({"ok": True, "vin": vehicle_data["vin"], "target": target})

    def retry_completion_notification(self, vehicle_id):
        return Handler._send_completion_notification(self, vehicle_id, failed_only=True)

    def resend_completion_notification(self, vehicle_id, data=None):
        data = data or {}
        requested_target = str(data.get("target", "")).strip().title() or None
        if requested_target not in (None, "Main", "Audit"):
            return self.send_json({"error": "Choose the main or audit notification."}, 400)
        return Handler._send_completion_notification(
            self, vehicle_id, target_override=requested_target,
            audit_spot_override=data.get("spot"),
        )

    def delete_duplicate_vehicle(self, vehicle_id):
        """Remove one mistaken duplicate and undo its current-period counters."""
        next_assignment = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle entry not found."}, 404)
            duplicate_count = execute(
                db, "SELECT COUNT(*) AS total FROM vehicles WHERE vin=?", (vehicle["vin"],)
            ).fetchone()["total"]
            if duplicate_count < 2:
                return self.send_json({"error": "This VIN has no duplicate entry."}, 409)

            archive = execute(
                db, "SELECT MAX(exported_at) AS cutoff FROM monthly_archives"
            ).fetchone()
            cutoff = archive["cutoff"] if archive else None
            vehicle_events = rows(
                db,
                "SELECT event_type,member_id,details,created_at FROM events WHERE vehicle_id=?",
                (vehicle_id,),
            )
            adjustments = {}
            for event in vehicle_events:
                if not event["member_id"] or (cutoff and event["created_at"] <= cutoff):
                    continue
                auto_delta = manual_delta = 0
                if event["event_type"] == "Assigned":
                    if str(event.get("details") or "").lower().startswith("manual"):
                        manual_delta = 1
                    else:
                        auto_delta = 1
                elif event["event_type"] == "Reassigned":
                    manual_delta = 1
                if auto_delta or manual_delta:
                    current = adjustments.setdefault(event["member_id"], [0, 0])
                    current[0] += auto_delta
                    current[1] += manual_delta

            freed_member_id = vehicle["assigned_to"] if vehicle["status"] == "Assigned" else None
            execute(db, "DELETE FROM events WHERE vehicle_id=?", (vehicle_id,))
            execute(db, "DELETE FROM vehicles WHERE id=?", (vehicle_id,))
            for member_id, (auto_delta, manual_delta) in adjustments.items():
                total_delta = auto_delta + manual_delta
                execute(db, """
                  UPDATE members SET
                    auto_count=CASE WHEN auto_count>=? THEN auto_count-? ELSE 0 END,
                    manual_count=CASE WHEN manual_count>=? THEN manual_count-? ELSE 0 END,
                    overall_load=CASE WHEN overall_load>=? THEN overall_load-? ELSE 0 END
                  WHERE id=?
                """, (auto_delta, auto_delta, manual_delta, manual_delta,
                      total_delta, total_delta, member_id))
            if freed_member_id:
                recalculate_member_load(db, freed_member_id)
                next_assignment = assign_oldest_waiting(db, freed_member_id)

        if next_assignment:
            queued_vehicle, free_member = next_assignment
            safe_notify_teams(queued_vehicle, free_member, "Auto")
        self.send_json({"ok": True, "vin": vehicle["vin"],
                        "autoAssigned": next_assignment[0]["vin"] if next_assignment else None})

    def create_upcoming_vehicle(self, data):
        vin = str(data.get("vin", "")).strip().upper()
        program = str(data.get("program", "")).strip()
        location = str(data.get("location", "")).strip().upper()
        comments = str(data.get("comments", "")).strip()
        if not vin or program not in PROGRAMS or location not in ("FREC", "CTC"):
            return self.send_json({"error": "Enter a VIN and select a valid program and location."}, 400)
        with DB_LOCK, connect() as db:
            if Handler.reject_same_day_duplicate(self, db, data, vin, program, location):
                return
            insert = "INSERT INTO vehicles(vin,program,location,comments,status) VALUES(?,?,?,?, 'Upcoming')"
            if USE_POSTGRES:
                insert += " RETURNING id"
            cursor = execute(db, insert, (vin, program, location, comments))
            vehicle_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
            execute(db, "INSERT INTO events(vehicle_id,event_type,details,created_at) VALUES(?,?,?,?)",
                    (vehicle_id, "Upcoming Added", "Pre-queue", now_iso()))
        self.send_json({"ok": True, "id": vehicle_id, "vin": vin}, 201)

    def activate_upcoming_vehicle(self, vehicle_id, data=None):
        data = data or {}
        mode = str(data.get("assignMode", "Auto"))
        if mode not in ("Auto", "Manual"):
            return self.send_json({"error": "Choose Auto or Manual assignment."}, 400)
        assigned_vehicle = assigned_member = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=? AND status='Upcoming'", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "This vehicle is not in the upcoming list."}, 409)
            if mode == "Manual":
                if not data.get("memberId"):
                    return self.send_json({"error": "Select a teammate for manual assignment."}, 400)
                lock = " FOR UPDATE" if USE_POSTGRES else ""
                member = execute(db, "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + lock,
                                 (int(data["memberId"]),)).fetchone()
                if not member:
                    return self.send_json({"error": "The selected teammate is no longer available. The vehicle remains Upcoming."}, 409)
            else:
                lock = " FOR UPDATE SKIP LOCKED" if USE_POSTGRES else ""
                member = execute(db, """
                  SELECT * FROM members WHERE is_active=1 AND available_today=1 AND current_load=0
                  ORDER BY overall_load,id LIMIT 1
                """ + lock).fetchone()
            stamp = now_iso()
            execute(db, "UPDATE vehicles SET status='Queued' WHERE id=?", (vehicle_id,))
            execute(db, "INSERT INTO events(vehicle_id,event_type,details,created_at) VALUES(?,?,?,?)",
                    (vehicle_id, "Vehicle Arrived", f"{mode} assignment selected", stamp))
            if member:
                updated = execute(db, "UPDATE vehicles SET status='Assigned',assigned_to=?,assignment_type=?,assigned_at=? WHERE id=? AND status='Queued'",
                                  (member["id"], mode, stamp, vehicle_id)).rowcount
                if updated == 1:
                    count_field = "manual_count" if mode == "Manual" else "auto_count"
                    execute(db, f"UPDATE members SET current_load=current_load+1,overall_load=overall_load+1,{count_field}={count_field}+1 WHERE id=?", (member["id"],))
                    execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                            (vehicle_id, "Assigned", member["id"], f"{mode} from upcoming", stamp))
                    assigned_vehicle, assigned_member = dict(vehicle), dict(member)
        sent = safe_notify_teams(assigned_vehicle, assigned_member, mode) if assigned_member else False
        self.send_json({"ok": True, "vin": vehicle["vin"],
                        "assignedTo": assigned_member["name"] if assigned_member else None,
                        "teamsSent": sent})

    def create_external_work(self, data):
        vin = str(data.get("vin", "")).strip().upper()
        program = str(data.get("program", "")).strip()
        location = str(data.get("location", "")).strip().upper()
        comments = str(data.get("comments", "")).strip()
        member_id = int(data.get("memberId", 0))
        work_status = str(data.get("status", "Assigned"))
        assigned_date = str(data.get("assignedDate", "")).strip()
        completed_date = str(data.get("completedDate", "")).strip()
        if not vin or program not in PROGRAMS or not location or work_status not in ("Assigned", "Completed"):
            return self.send_json({"error": "Enter valid external work details."}, 400)
        date_pattern = r"\d{4}-\d{2}-\d{2}"
        if assigned_date and not re.fullmatch(date_pattern, assigned_date):
            return self.send_json({"error": "Assigned date must be a valid date."}, 400)
        if completed_date and not re.fullmatch(date_pattern, completed_date):
            return self.send_json({"error": "Completion date must be a valid date."}, 400)
        assigned_at = assigned_date + "T12:00:00+00:00" if assigned_date else now_iso()
        completed_at = (completed_date or assigned_date) + "T12:00:00+00:00" if work_status == "Completed" and (completed_date or assigned_date) else (now_iso() if work_status == "Completed" else None)
        with DB_LOCK, connect() as db:
            begin_write(db)
            if Handler.reject_same_day_duplicate(self, db, data, vin, program, location, assigned_date or None):
                return
            member = execute(db, "SELECT * FROM members WHERE id=? AND is_active=1", (member_id,)).fetchone()
            if not member:
                return self.send_json({"error": "Select an active teammate."}, 400)
            insert = """
              INSERT INTO vehicles(vin,program,location,comments,status,assigned_to,
                                   assignment_type,assigned_at,completed_at)
              VALUES(?,?,?,?,?,?,?,?,?)
            """
            if USE_POSTGRES:
                insert += " RETURNING id"
            cursor = execute(db, insert, (vin, program, location, comments, work_status, member_id,
                                          "External", assigned_at, completed_at))
            vehicle_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
            execute(db, "UPDATE members SET overall_load=overall_load+1 WHERE id=?", (member_id,))
            recalculate_member_load(db, member_id)
            stamp = completed_at or assigned_at
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Assigned", member_id, "External", assigned_at))
            if work_status == "Completed":
                execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                        (vehicle_id, "Completed", member_id, "External work recorded as completed", stamp))
            vehicle = {"id": vehicle_id, "vin": vin, "program": program, "location": location,
                       "comments": comments, "status": work_status, "assignment_type": "External"}
            member_data = dict(member)
        send_teams = bool(data.get("sendTeams"))
        sent = safe_notify_teams(vehicle, member_data, "External") if send_teams else False
        self.send_json({"ok": True, "vin": vin, "assignedTo": member_data["name"],
                        "status": work_status, "teamsSent": sent})

    def create_vehicle(self, data):
        vin = str(data["vin"]).strip().upper()
        program = str(data["program"]).strip()
        location = str(data["location"]).strip()
        if not vin or not program or not location:
            return self.send_json({"error": "VIN, program and location are required."}, 400)
        if program not in PROGRAMS:
            return self.send_json({"error": "Select a valid vehicle program."}, 400)
        with DB_LOCK, connect() as db:
            if Handler.reject_same_day_duplicate(self, db, data, vin, program, location):
                return
            insert = "INSERT INTO vehicles(vin,program,location,comments) VALUES(?,?,?,?)"
            if USE_POSTGRES:
                insert += " RETURNING id"
            cursor = execute(db, insert,
                (vin, program, location, str(data.get("comments", "")).strip())
            )
            vehicle_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
        if data.get("assignMode") in ("Auto", "Manual"):
            return self.assign_vehicle(vehicle_id, data)
        self.send_json({"ok": True, "id": vehicle_id}, 201)

    def edit_vehicle(self, vehicle_id, data):
        vin = str(data.get("vin", "")).strip().upper()
        program = str(data.get("program", "")).strip()
        location = str(data.get("location", "")).strip()
        comments = str(data.get("comments", "")).strip()
        requested_member_id = int(data["memberId"]) if data.get("memberId") else None
        if not vin or program not in PROGRAMS or not location or len(location) > 50:
            return self.send_json({"error": "Enter a VIN and select a valid program and location."}, 400)
        assigned_member = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle entry not found."}, 404)
            if vehicle["status"] == "Completed":
                return self.send_json({"error": "Completed vehicle history cannot be edited."}, 409)
            old_member_id = vehicle["assigned_to"]
            new_member_id = old_member_id
            assignee_changed = False
            previous_member = None
            if old_member_id and requested_member_id and requested_member_id != old_member_id:
                lock = " FOR UPDATE" if USE_POSTGRES else ""
                new_member = execute(
                    db, "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + lock,
                    (requested_member_id,),
                ).fetchone()
                if not new_member:
                    return self.send_json({"error": "The selected teammate is no longer available."}, 409)
                previous_member = execute(db, "SELECT * FROM members WHERE id=?", (old_member_id,)).fetchone()
                assignment_event = execute(db, """
                  SELECT * FROM events WHERE vehicle_id=? AND member_id=?
                  AND event_type IN ('Assigned','Reassigned') ORDER BY created_at DESC,id DESC LIMIT 1
                """, (vehicle_id, old_member_id)).fetchone()
                archive = execute(db, "SELECT MAX(exported_at) AS cutoff FROM monthly_archives").fetchone()
                cutoff = archive["cutoff"] if archive else None
                if assignment_event and (not cutoff or assignment_event["created_at"] > cutoff):
                    manual = assignment_event["event_type"] == "Reassigned" or str(
                        assignment_event["details"] or "").lower().startswith("manual")
                    external = str(assignment_event["details"] or "").lower().startswith("external")
                    if external:
                        execute(db, "UPDATE members SET overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?", (old_member_id,))
                        execute(db, "UPDATE members SET overall_load=overall_load+1 WHERE id=?", (requested_member_id,))
                    else:
                        field = "manual_count" if manual else "auto_count"
                        execute(db, f"""
                          UPDATE members SET {field}=CASE WHEN {field}>0 THEN {field}-1 ELSE 0 END,
                          overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?
                        """, (old_member_id,))
                        execute(db, f"UPDATE members SET {field}={field}+1,overall_load=overall_load+1 WHERE id=?",
                                (requested_member_id,))
                new_member_id = requested_member_id
                assignee_changed = True
            details = f"Corrected {vehicle['vin']} / {vehicle['program']} / {vehicle['location']}"
            execute(db, "UPDATE vehicles SET vin=?,program=?,location=?,comments=?,assigned_to=? WHERE id=?",
                    (vin, program, location, comments, new_member_id, vehicle_id))
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Assignee Corrected" if assignee_changed else "Corrected",
                     new_member_id, details, now_iso()))
            if assignee_changed:
                execute(db, "UPDATE vehicles SET ticket_assigned=0,ticket_assigned_at=NULL WHERE id=?",
                        (vehicle_id,))
                recalculate_member_load(db, old_member_id)
                recalculate_member_load(db, new_member_id)
            if new_member_id:
                assigned_member = execute(
                    db, "SELECT * FROM members WHERE id=?", (new_member_id,)
                ).fetchone()
        sent = False
        if assigned_member:
            notification_vehicle = {"vin": vin, "program": program, "location": location,
                                    "comments": comments}
            if previous_member:
                notification_vehicle["previous_name"] = previous_member["name"]
            sent = safe_notify_teams(notification_vehicle, dict(assigned_member),
                                     "Assignee Corrected" if previous_member else "Corrected")
        self.send_json({"ok": True, "vin": vin, "teamsSent": sent,
                        "assigneeChanged": bool(previous_member)})

    def cancel_assignment(self, vehicle_id):
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle or vehicle["status"] not in ("Assigned", "On Hold", "Ready"):
                return self.send_json({"error": "This vehicle has no active assignment to cancel."}, 409)
            member = execute(db, "SELECT * FROM members WHERE id=?", (vehicle["assigned_to"],)).fetchone()
            assignment_event = execute(db, """
              SELECT * FROM events WHERE vehicle_id=? AND member_id=?
              AND event_type IN ('Assigned','Reassigned') ORDER BY created_at DESC,id DESC LIMIT 1
            """, (vehicle_id, vehicle["assigned_to"])).fetchone()
            archive = execute(db, "SELECT MAX(exported_at) AS cutoff FROM monthly_archives").fetchone()
            cutoff = archive["cutoff"] if archive else None
            if assignment_event and (not cutoff or assignment_event["created_at"] > cutoff):
                manual = assignment_event["event_type"] == "Reassigned" or str(
                    assignment_event["details"] or "").lower().startswith("manual")
                external = str(assignment_event["details"] or "").lower().startswith("external")
                if external:
                    execute(db, "UPDATE members SET overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?", (vehicle["assigned_to"],))
                else:
                    field = "manual_count" if manual else "auto_count"
                    execute(db, f"""
                      UPDATE members SET {field}=CASE WHEN {field}>0 THEN {field}-1 ELSE 0 END,
                      overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?
                    """, (vehicle["assigned_to"],))
            execute(db, """
              UPDATE vehicles SET status='Queued',assigned_to=NULL,assignment_type=NULL,
              assigned_at=NULL,completed_at=NULL,previous_assignee=NULL,
              reassignment_reason=NULL,hold_reason=NULL,held_at=NULL,
              ticket_assigned=0,ticket_assigned_at=NULL WHERE id=?
            """, (vehicle_id,))
            recalculate_member_load(db, vehicle["assigned_to"])
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Assignment Cancelled", vehicle["assigned_to"], "Manager correction", now_iso()))
            vehicle_data = dict(vehicle)
            member_data = dict(member) if member else {"name": "Unknown"}
        sent = safe_notify_teams(vehicle_data, member_data, "Cancelled")
        self.send_json({"ok": True, "vin": vehicle_data["vin"], "teamsSent": sent})

    def cancel_vehicle(self, vehicle_id, data):
        reason = str(data.get("reason", "")).strip()
        if not reason:
            return self.send_json({"error": "Enter why this vehicle is being cancelled."}, 400)
        next_assignment = None
        next_kind = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle entry not found."}, 404)
            if vehicle["status"] in ("Completed", "Cancelled"):
                return self.send_json({"error": "This vehicle is already final and cannot be cancelled."}, 409)
            member = None
            member_id = vehicle["assigned_to"]
            if member_id:
                member = execute(db, "SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
                assignment_event = execute(db, """
                  SELECT * FROM events WHERE vehicle_id=? AND member_id=?
                  AND event_type IN ('Assigned','Reassigned') ORDER BY created_at DESC,id DESC LIMIT 1
                """, (vehicle_id, member_id)).fetchone()
                archive = execute(db, "SELECT MAX(exported_at) AS cutoff FROM monthly_archives").fetchone()
                cutoff = archive["cutoff"] if archive else None
                if assignment_event and (not cutoff or assignment_event["created_at"] > cutoff):
                    manual = assignment_event["event_type"] == "Reassigned" or str(
                        assignment_event["details"] or "").lower().startswith("manual")
                    external = str(assignment_event["details"] or "").lower().startswith("external")
                    if external:
                        execute(db, "UPDATE members SET overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?", (member_id,))
                    else:
                        field = "manual_count" if manual else "auto_count"
                        execute(db, f"""
                          UPDATE members SET {field}=CASE WHEN {field}>0 THEN {field}-1 ELSE 0 END,
                          overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?
                        """, (member_id,))
            stamp = now_iso()
            execute(db, """
              UPDATE vehicles SET status='Cancelled',cancellation_reason=?,cancelled_at=? WHERE id=?
            """, (reason, stamp, vehicle_id))
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Vehicle Cancelled", member_id, reason, stamp))
            if member_id:
                recalculate_member_load(db, member_id)
                next_assignment = resume_oldest_held(db, member_id)
                next_kind = "Resumed" if next_assignment else None
                if not next_assignment:
                    next_assignment = assign_oldest_waiting(db, member_id)
                    next_kind = "Auto" if next_assignment else None
            vehicle_data = dict(vehicle)
            vehicle_data["cancellation_reason"] = reason
            member_data = dict(member) if member else {"name": "Unassigned"}
        cancelled_sent = (safe_notify_teams(vehicle_data, member_data, "Vehicle Cancelled")
                          if vehicle_data["status"] != "Upcoming" else False)
        if next_assignment:
            next_vehicle, free_member = next_assignment
            next_sent = safe_notify_teams(next_vehicle, free_member, next_kind)
            return self.send_json({"ok": True, "vin": vehicle_data["vin"],
                                   "autoAssigned": next_vehicle["vin"] if next_kind == "Auto" else None,
                                   "resumed": next_vehicle["vin"] if next_kind == "Resumed" else None,
                                   "assignedTo": free_member["name"], "teamsSent": cancelled_sent,
                                   "nextTeamsSent": next_sent})
        self.send_json({"ok": True, "vin": vehicle_data["vin"], "autoAssigned": None,
                        "resumed": None, "teamsSent": cancelled_sent})

    def assign_vehicle(self, vehicle_id, data):
        mode = data.get("assignMode", "Auto")
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle or vehicle["status"] != "Queued":
                return self.send_json({"error": "Vehicle is not available to assign."}, 409)
            if mode == "Manual":
                lock = " FOR UPDATE" if USE_POSTGRES else ""
                member = execute(db,
                    "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + lock,
                    (int(data["memberId"]),)
                ).fetchone()
            else:
                lock = " FOR UPDATE SKIP LOCKED" if USE_POSTGRES else ""
                member = execute(db, """
                  SELECT * FROM members WHERE is_active=1 AND available_today=1 AND current_load=0
                  ORDER BY overall_load, id LIMIT 1
                """ + lock).fetchone()
            if not member:
                return self.send_json({"error": "No available teammate for this location."}, 409)
            stamp = now_iso()
            updated = execute(db,
                "UPDATE vehicles SET status='Assigned',assigned_to=?,assignment_type=?,assigned_at=? WHERE id=? AND status='Queued'",
                (member["id"], mode, stamp, vehicle_id)
            ).rowcount
            if updated != 1:
                return self.send_json({"error": "Vehicle was assigned by someone else. Refresh and try again."}, 409)
            count_field = "manual_count" if mode == "Manual" else "auto_count"
            execute(db, f"UPDATE members SET current_load=current_load+1,overall_load=overall_load+1,{count_field}={count_field}+1 WHERE id=?", (member["id"],))
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                       (vehicle_id, "Assigned", member["id"], mode, stamp))
            result_vehicle, result_member = dict(vehicle), dict(member)
        sent = safe_notify_teams(result_vehicle, result_member, mode)
        self.send_json({"ok": True, "assignedTo": result_member["name"], "teamsSent": sent})

    def assign_ticket(self, vehicle_id):
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle entry not found."}, 404)
            if not vehicle["assigned_to"] or vehicle["status"] in ("Queued", "Cancelled"):
                return self.send_json({"error": "A ticket can be recorded only after the vehicle is assigned."}, 409)
            if vehicle["ticket_assigned"]:
                return self.send_json({"ok": True, "vin": vehicle["vin"],
                                       "ticketAssignedAt": vehicle["ticket_assigned_at"]})
            stamp = now_iso()
            execute(db, "UPDATE vehicles SET ticket_assigned=1,ticket_assigned_at=? WHERE id=?",
                    (stamp, vehicle_id))
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Ticket Assigned", vehicle["assigned_to"], "Manager recorded ticket assignment", stamp))
            member = execute(db, "SELECT * FROM members WHERE id=?", (vehicle["assigned_to"],)).fetchone()
            vehicle_data = dict(vehicle)
            member_data = dict(member) if member else {"name": "Unknown"}
        notification_sent = safe_notify_teams(vehicle_data, member_data, "Ticket Assigned")
        self.send_json({"ok": True, "vin": vehicle["vin"], "ticketAssignedAt": stamp,
                        "teamsSent": notification_sent})

    def _notify_audit(self, vehicle_id, spot):
        with connect() as db:
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle or vehicle["status"] != "Completed" or not vehicle["assigned_to"]:
                return False, "Vehicle must be completed before it can be sent for audit."
            if vehicle["audit_sent"]:
                return True, None
            member = execute(db, "SELECT * FROM members WHERE id=?", (vehicle["assigned_to"],)).fetchone()
        if not notify_audit_teams(dict(vehicle), dict(member), spot):
            return False, "Audit Teams did not accept the notification. Check the audit webhook."
        stamp = now_iso()
        with DB_LOCK, connect() as db:
            execute(db, "UPDATE vehicles SET audit_sent=1,audit_spot=?,audit_sent_at=? WHERE id=?",
                    (spot, stamp, vehicle_id))
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Sent for Audit", vehicle["assigned_to"], f"Spot {spot}", stamp))
        return True, None

    def send_vehicle_for_audit(self, vehicle_id, data):
        spot = str(data.get("spot", "")).strip()
        if not spot:
            return self.send_json({"error": "Enter the audit spot number."}, 400)
        sent, error = Handler._notify_audit(self, vehicle_id, spot)
        if not sent:
            return self.send_json({"error": error}, 502)
        self.send_json({"ok": True, "auditSent": True, "spot": spot})

    def complete_vehicle(self, vehicle_id, data=None):
        data = data or {}
        audit_requested = bool(data.get("sendForAudit"))
        audit_spot = str(data.get("spot", "")).strip()
        if audit_requested and not audit_spot:
            return self.send_json({"error": "Enter the audit spot number."}, 400)
        next_assignment = None
        next_kind = None
        completed_vehicle = None
        completed_member = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            if not vehicle or vehicle["status"] != "Assigned":
                return self.send_json({"error": "Vehicle is not currently assigned."}, 409)
            member = execute(db, "SELECT * FROM members WHERE id=?", (vehicle["assigned_to"],)).fetchone()
            stamp = now_iso()
            execute(db, """
              UPDATE vehicles SET status='Completed',completed_at=?,audit_spot=? WHERE id=?
            """, (stamp, audit_spot if audit_requested else vehicle["audit_spot"], vehicle_id))
            recalculate_member_load(db, vehicle["assigned_to"])
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,created_at) VALUES(?,?,?,?)",
                       (vehicle_id, "Completed", vehicle["assigned_to"], stamp))
            next_assignment = resume_oldest_held(db, vehicle["assigned_to"])
            next_kind = "Resumed" if next_assignment else None
            if not next_assignment:
                next_assignment = assign_oldest_waiting(db, vehicle["assigned_to"])
                next_kind = "Auto" if next_assignment else None
            completed_vehicle = dict(vehicle)
            completed_member = dict(member) if member else {"name": "Unknown"}
        completed_sent = (False if audit_requested else
                          safe_notify_teams(completed_vehicle, completed_member, "Completed"))
        audit_sent = False
        audit_error = None
        if audit_requested:
            audit_sent, audit_error = Handler._notify_audit(self, vehicle_id, audit_spot)
        notice_sent = audit_sent if audit_requested else completed_sent
        notice_target = "Audit" if audit_requested else "Main"
        notice_error = audit_error if audit_requested else (
            None if completed_sent else "Teams did not accept the completion notification."
        )
        with DB_LOCK, connect() as db:
            execute(db, """
              UPDATE vehicles
              SET completion_notice_status=?,completion_notice_target=?,completion_notice_error=?
              WHERE id=?
            """, ("Sent" if notice_sent else "Failed", notice_target, notice_error, vehicle_id))
        if next_assignment:
            next_vehicle, free_member = next_assignment
            queue_sent = safe_notify_teams(next_vehicle, free_member, next_kind)
            return self.send_json({"ok": True,
                                   "autoAssigned": next_vehicle["vin"] if next_kind == "Auto" else None,
                                   "resumed": next_vehicle["vin"] if next_kind == "Resumed" else None,
                                   "assignedTo": free_member["name"], "teamsSent": completed_sent,
                                   "queueTeamsSent": queue_sent, "auditSent": audit_sent,
                                   "auditError": audit_error})
        self.send_json({"ok": True, "autoAssigned": None, "resumed": None,
                        "teamsSent": completed_sent, "auditSent": audit_sent,
                        "auditError": audit_error})

    def hold_vehicle(self, vehicle_id, data):
        reason = str(data.get("reason", "")).strip()
        if not reason:
            return self.send_json({"error": "Enter why this vehicle is waiting."}, 400)
        next_assignment = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(
                db, "SELECT * FROM vehicles WHERE id=? AND status='Assigned'", (vehicle_id,)
            ).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle is not currently assigned."}, 409)
            member = execute(db, "SELECT * FROM members WHERE id=?", (vehicle["assigned_to"],)).fetchone()
            stamp = now_iso()
            execute(
                db,
                "UPDATE vehicles SET status='On Hold',hold_reason=?,held_at=? WHERE id=?",
                (reason, stamp, vehicle_id),
            )
            recalculate_member_load(db, vehicle["assigned_to"])
            execute(
                db,
                "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                (vehicle_id, "On Hold", vehicle["assigned_to"], reason, stamp),
            )
            next_assignment = assign_oldest_waiting(db, vehicle["assigned_to"])
            held_vehicle = dict(vehicle)
            held_vehicle["hold_reason"] = reason
            held_member = dict(member) if member else {"name": "Unknown"}
        held_sent = safe_notify_teams(held_vehicle, held_member, "On Hold")
        if next_assignment:
            queued_vehicle, free_member = next_assignment
            queue_sent = safe_notify_teams(queued_vehicle, free_member, "Auto")
            return self.send_json({"ok": True, "autoAssigned": queued_vehicle["vin"],
                                   "assignedTo": free_member["name"], "teamsSent": held_sent,
                                   "queueTeamsSent": queue_sent})
        self.send_json({"ok": True, "autoAssigned": None, "teamsSent": held_sent})

    def resume_vehicle(self, vehicle_id):
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(
                db, "SELECT * FROM vehicles WHERE id=? AND status IN ('On Hold','Ready')", (vehicle_id,)
            ).fetchone()
            if not vehicle:
                return self.send_json({"error": "Vehicle is not currently on hold."}, 409)
            lock = " FOR UPDATE" if USE_POSTGRES else ""
            member = execute(
                db,
                "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + lock,
                (vehicle["assigned_to"],),
            ).fetchone()
            if not member:
                if vehicle["status"] != "Ready":
                    stamp = now_iso()
                    execute(db, "UPDATE vehicles SET status='Ready' WHERE id=?", (vehicle_id,))
                    execute(
                        db,
                        "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                        (vehicle_id, "Ready", vehicle["assigned_to"], vehicle["hold_reason"], stamp),
                    )
                return self.send_json({"ok": True, "vin": vehicle["vin"], "pending": True})
            stamp = now_iso()
            execute(db, "UPDATE vehicles SET status='Assigned' WHERE id=?", (vehicle_id,))
            recalculate_member_load(db, vehicle["assigned_to"])
            execute(
                db,
                "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                (vehicle_id, "Resumed", vehicle["assigned_to"], vehicle["hold_reason"], stamp),
            )
            result_vehicle, result_member = dict(vehicle), dict(member)
        sent = safe_notify_teams(result_vehicle, result_member, "Resumed")
        self.send_json({"ok": True, "vin": result_vehicle["vin"], "teamsSent": sent})

    def reassign_vehicle(self, vehicle_id, data):
        new_member_id = int(data["memberId"])
        reason = str(data.get("reason", "")).strip()
        with DB_LOCK, connect() as db:
            begin_write(db)
            vehicle = execute(db, "SELECT * FROM vehicles WHERE id=? AND status='Assigned'", (vehicle_id,)).fetchone()
            lock = " FOR UPDATE" if USE_POSTGRES else ""
            member = execute(db, "SELECT * FROM members WHERE id=? AND is_active=1 AND available_today=1 AND current_load=0" + lock, (new_member_id,)).fetchone()
            if not vehicle or not member:
                return self.send_json({"error": "Vehicle or selected teammate is no longer available."}, 409)
            old_id, stamp = vehicle["assigned_to"], now_iso()
            previous_member = execute(db, "SELECT name FROM members WHERE id=?", (old_id,)).fetchone()
            assignment_event = execute(db, """
              SELECT event_type,details,created_at FROM events WHERE vehicle_id=?
              AND event_type IN ('Assigned','Reassigned','Assignee Corrected') ORDER BY created_at DESC,id DESC LIMIT 1
            """, (vehicle_id,)).fetchone()
            archive = execute(db, "SELECT MAX(exported_at) AS cutoff FROM monthly_archives").fetchone()
            cutoff = archive["cutoff"] if archive else None
            execute(db, "UPDATE vehicles SET previous_assignee=?,assigned_to=?,assignment_type='Manual',assigned_at=?,reassignment_reason=?,ticket_assigned=0,ticket_assigned_at=NULL WHERE id=?",
                       (old_id, new_member_id, stamp, reason, vehicle_id))
            if assignment_event and (not cutoff or assignment_event["created_at"] > cutoff):
                assignment_type = str(vehicle["assignment_type"] or "Auto").lower()
                if assignment_type in ("manual", "reassigned"):
                    count_field = "manual_count"
                elif assignment_type == "external":
                    count_field = None
                else:
                    count_field = "auto_count"
                execute(db, "UPDATE members SET overall_load=CASE WHEN overall_load>0 THEN overall_load-1 ELSE 0 END WHERE id=?", (old_id,))
                if count_field:
                    execute(db, f"UPDATE members SET {count_field}=CASE WHEN {count_field}>0 THEN {count_field}-1 ELSE 0 END WHERE id=?", (old_id,))
            execute(db, "UPDATE members SET overall_load=overall_load+1,manual_count=manual_count+1 WHERE id=?", (new_member_id,))
            recalculate_member_load(db, old_id)
            recalculate_member_load(db, new_member_id)
            execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                       (vehicle_id, "Reassigned", new_member_id, reason, stamp))
            result_vehicle, result_member = dict(vehicle), dict(member)
            result_vehicle["previous_name"] = previous_member["name"] if previous_member else ""
            result_vehicle["reassignment_reason"] = reason
        sent = safe_notify_teams(result_vehicle, result_member, "Reassigned")
        self.send_json({"ok": True, "assignedTo": result_member["name"], "teamsSent": sent})

    def set_availability(self, member_id, data):
        available = 1 if data.get("available") else 0
        next_assignment = None
        next_kind = None
        with DB_LOCK, connect() as db:
            begin_write(db)
            if execute(db, "UPDATE members SET available_today=? WHERE id=? AND is_active=1", (available, member_id)).rowcount != 1:
                return self.send_json({"error": "Teammate is inactive or does not exist."}, 409)
            if available:
                next_assignment = resume_oldest_held(db, member_id)
                next_kind = "Resumed" if next_assignment else None
                if not next_assignment:
                    next_assignment = assign_oldest_waiting(db, member_id)
                    next_kind = "Auto" if next_assignment else None
        if next_assignment:
            next_vehicle, free_member = next_assignment
            sent = safe_notify_teams(next_vehicle, free_member, next_kind)
            return self.send_json({"ok": True,
                                   "autoAssigned": next_vehicle["vin"] if next_kind == "Auto" else None,
                                   "resumed": next_vehicle["vin"] if next_kind == "Resumed" else None,
                                   "assignedTo": free_member["name"], "teamsSent": sent})
        self.send_json({"ok": True, "autoAssigned": None, "resumed": None})


if __name__ == "__main__":
    os.chdir(ROOT)
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Vehicle Assignment app: http://localhost:{PORT}")
    print(f"Manager view: http://localhost:{PORT}/manager")
    print(f"Team view:    http://localhost:{PORT}/team")
    if not MANAGER_PASSWORD or not TEAM_PASSWORD or not ADMIN_PASSWORD:
        print("WARNING: Set MANAGER_PASSWORD, TEAM_PASSWORD, and ADMIN_PASSWORD before sharing the app.")
    server.serve_forever()
