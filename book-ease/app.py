"""
Seat-booking backend for limited-capacity events.

Hard-gate design (see README for the full argument):

G1 No oversell      -> `UPDATE events SET available = available - ? WHERE id = ? AND available >= ?`
                       and we check rowcount == 1. Backed by a table CHECK constraint
                       (available >= 0 AND available <= capacity), so even a buggy code path
                       cannot oversell or over-release. All writes run inside BEGIN IMMEDIATE.
G2 TTL release      -> holds carry expires_at. Expired holds are swept (a) by a background
                       thread and (b) lazily at the start of every request that reads or
                       writes inventory. A sweep flips status held->expired with a
                       conditional UPDATE and only then returns the seats (rowcount check),
                       so seats can never be returned twice.
G3 Idempotent confirm -> partial UNIQUE index on (user_id, confirm_key). Replays with the same
                       key return the same booking.
G4 Ownership        -> every reservation query/update includes `user_id = <token user>`;
                       someone else's reservation looks like a 404.
"""
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from functools import wraps

import jwt
from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "booking.db"))
JWT_SECRET = os.environ.get("JWT_SECRET", "dev-only-change-me")
HOLD_TTL_SECONDS = int(os.environ.get("HOLD_TTL_SECONDS", "120"))
MAX_SEATS_PER_HOLD = int(os.environ.get("MAX_SEATS_PER_HOLD", "10"))
MAX_ACTIVE_HOLDS_PER_USER = int(os.environ.get("MAX_ACTIVE_HOLDS_PER_USER", "5"))
SWEEP_INTERVAL_SECONDS = float(os.environ.get("SWEEP_INTERVAL_SECONDS", "5"))
TOKEN_TTL_SECONDS = 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('user', 'organiser')),
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    organiser_id INTEGER NOT NULL REFERENCES users(id),
    title        TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    starts_at    TEXT,
    capacity     INTEGER NOT NULL CHECK (capacity > 0),
    available    INTEGER NOT NULL,
    created_at   REAL NOT NULL,
    -- G1 safety net: the database itself refuses to oversell or over-release.
    CHECK (available >= 0 AND available <= capacity)
);

CREATE TABLE IF NOT EXISTS reservations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER NOT NULL REFERENCES events(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    seats       INTEGER NOT NULL CHECK (seats > 0),
    status      TEXT NOT NULL CHECK (status IN ('held', 'confirmed', 'cancelled', 'expired')),
    expires_at  REAL NOT NULL,
    confirm_key TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

-- G3: one idempotency key per user can only ever map to one reservation.
CREATE UNIQUE INDEX IF NOT EXISTS ux_confirm_key
    ON reservations (user_id, confirm_key) WHERE confirm_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_res_user ON reservations (user_id, id);
CREATE INDEX IF NOT EXISTS ix_res_held ON reservations (status, expires_at);
"""

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --------------------------------------------------------------------------- db helpers
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)  # autocommit; we BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db():
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx(db):
    """BEGIN IMMEDIATE takes the write lock up front, so concurrent writers queue instead of
    interleaving. Commit on normal exit (including an early `return`), roll back on error."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


def sweep_expired(db, now):
    """Release seats of lapsed holds. Must be called inside a write transaction.

    The status flip is conditional (`AND status = 'held'`) and the seats are only given back
    when that UPDATE actually changed a row, so a hold can never release its seats twice."""
    rows = db.execute(
        "SELECT id, event_id, seats FROM reservations WHERE status = 'held' AND expires_at <= ?",
        (now,),
    ).fetchall()
    released = 0
    for r in rows:
        cur = db.execute(
            "UPDATE reservations SET status = 'expired', updated_at = ? WHERE id = ? AND status = 'held'",
            (now, r["id"]),
        )
        if cur.rowcount == 1:
            db.execute("UPDATE events SET available = available + ? WHERE id = ?", (r["seats"], r["event_id"]))
            released += 1
    return released


def sweep_if_needed(db):
    """Cheap read first; only take the write lock if something has actually expired."""
    now = time.time()
    has_expired = db.execute(
        "SELECT 1 FROM reservations WHERE status = 'held' AND expires_at <= ? LIMIT 1", (now,)
    ).fetchone()
    if has_expired:
        with write_tx(db):
            sweep_expired(db, time.time())


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


# --------------------------------------------------------------------------- app
app = Flask(__name__, static_folder="static", static_url_path="/static")
init_db()


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def err(message, status):
    return jsonify({"error": message}), status


def auth_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return err("Authentication required", 401)
        try:
            payload = jwt.decode(header[7:], JWT_SECRET, algorithms=["HS256"])
            user_id = int(payload["sub"])
        except (jwt.PyJWTError, KeyError, ValueError):
            return err("Invalid or expired token", 401)
        user = get_db().execute("SELECT id, email, role FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            return err("Invalid or expired token", 401)
        g.user = user
        return fn(*args, **kwargs)

    return wrapper


def make_token(user_id):
    now = int(time.time())
    # PyJWT >= 2.10 requires `sub` to be a string.
    return jwt.encode({"sub": str(user_id), "iat": now, "exp": now + TOKEN_TTL_SECONDS}, JWT_SECRET, algorithm="HS256")


def as_int(value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if lo <= value <= hi else None


def reservation_json(row, now=None):
    now = now or time.time()
    out = {
        "id": row["id"],
        "event_id": row["event_id"],
        "seats": row["seats"],
        "status": row["status"],
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if "event_title" in row.keys():
        out["event_title"] = row["event_title"]
    if row["status"] == "held":
        out["seconds_left"] = max(0, round(row["expires_at"] - now, 1))
    return out


# --------------------------------------------------------------------------- auth routes
@app.post("/api/signup")
def signup():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    role = data.get("role", "user")
    if not EMAIL_RE.match(email) or len(email) > 254:
        return err("A valid email is required", 400)
    if len(password) < 8 or len(password) > 128:
        return err("Password must be 8-128 characters", 400)
    if role not in ("user", "organiser"):
        return err("role must be 'user' or 'organiser'", 400)
    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO users (email, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            (email, generate_password_hash(password), role, time.time()),
        )
    except sqlite3.IntegrityError:
        return err("Email already registered", 409)
    uid = cur.lastrowid
    return jsonify({"token": make_token(uid), "user": {"id": uid, "email": email, "role": role}}), 201


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if user is None or not check_password_hash(user["password_hash"], password):
        return err("Invalid email or password", 401)
    return jsonify({"token": make_token(user["id"]), "user": {"id": user["id"], "email": user["email"], "role": user["role"]}})


@app.get("/api/me")
@auth_required
def me():
    return jsonify({"id": g.user["id"], "email": g.user["email"], "role": g.user["role"]})


# --------------------------------------------------------------------------- events
def event_json(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"],
        "starts_at": row["starts_at"],
        "capacity": row["capacity"],
        "available": row["available"],
        "organiser_id": row["organiser_id"],
    }


@app.post("/api/events")
@auth_required
def create_event():
    if g.user["role"] != "organiser":
        return err("Only organisers can create events", 403)
    data = request.get_json(silent=True) or {}
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    starts_at = str(data.get("starts_at", "")).strip() or None
    capacity = as_int(data.get("capacity"), 1, 100000)
    if not title or len(title) > 200:
        return err("Title is required (max 200 chars)", 400)
    if len(description) > 2000:
        return err("Description too long (max 2000 chars)", 400)
    if capacity is None:
        return err("capacity must be an integer between 1 and 100000", 400)
    db = get_db()
    cur = db.execute(
        "INSERT INTO events (organiser_id, title, description, starts_at, capacity, available, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (g.user["id"], title, description, starts_at, capacity, capacity, time.time()),
    )
    row = db.execute("SELECT * FROM events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(event_json(row)), 201


@app.get("/api/events")
@auth_required
def list_events():
    db = get_db()
    sweep_if_needed(db)
    rows = db.execute("SELECT * FROM events ORDER BY id DESC").fetchall()
    return jsonify({"events": [event_json(r) for r in rows], "server_time": time.time()})


@app.get("/api/events/<int:event_id>")
@auth_required
def get_event(event_id):
    db = get_db()
    sweep_if_needed(db)
    row = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return err("Event not found", 404)
    return jsonify(event_json(row))


# --------------------------------------------------------------------------- hold / confirm / cancel
@app.post("/api/events/<int:event_id>/hold")
@auth_required
def hold(event_id):
    data = request.get_json(silent=True) or {}
    seats = as_int(data.get("seats"), 1, MAX_SEATS_PER_HOLD)
    if seats is None:
        return err(f"seats must be an integer between 1 and {MAX_SEATS_PER_HOLD}", 400)
    db = get_db()
    now = time.time()
    with write_tx(db):
        sweep_expired(db, now)
        if db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
            return err("Event not found", 404)

        active = db.execute(
            "SELECT COUNT(*) AS n FROM reservations WHERE user_id = ? AND status = 'held' AND expires_at > ?",
            (g.user["id"], now),
        ).fetchone()["n"]
        if active >= MAX_ACTIVE_HOLDS_PER_USER:
            return err(f"You already have {active} active holds; confirm or cancel one first", 429)

        # G1: the guarded decrement. Succeeds only if enough seats are left, atomically.
        cur = db.execute(
            "UPDATE events SET available = available - ? WHERE id = ? AND available >= ?",
            (seats, event_id, seats),
        )
        if cur.rowcount != 1:
            return err("Not enough seats available", 409)

        cur = db.execute(
            "INSERT INTO reservations (event_id, user_id, seats, status, expires_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'held', ?, ?, ?)",
            (event_id, g.user["id"], seats, now + HOLD_TTL_SECONDS, now, now),
        )
        row = db.execute("SELECT * FROM reservations WHERE id = ?", (cur.lastrowid,)).fetchone()
    body = reservation_json(row, now)
    body["server_time"] = now
    return jsonify(body), 201


@app.post("/api/reservations/<int:res_id>/confirm")
@auth_required
def confirm(res_id):
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key or len(key) > 128:
        return err("Idempotency-Key header is required (max 128 chars)", 400)
    db = get_db()
    uid = g.user["id"]
    now = time.time()
    with write_tx(db):
        sweep_expired(db, now)

        # Replay of an earlier confirm with the same key (G3).
        prior = db.execute(
            "SELECT * FROM reservations WHERE user_id = ? AND confirm_key = ?", (uid, key)
        ).fetchone()
        if prior is not None:
            if prior["id"] != res_id:
                return err("Idempotency-Key was already used for a different reservation", 409)
            body = reservation_json(prior, now)
            body["idempotent_replay"] = True
            return jsonify(body), 200

        # First confirm: conditional transition held -> confirmed, only for the owner (G4)
        # and only while the TTL has not lapsed (G2).
        cur = db.execute(
            "UPDATE reservations SET status = 'confirmed', confirm_key = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'held' AND expires_at > ?",
            (key, now, res_id, uid, now),
        )
        if cur.rowcount == 1:
            row = db.execute("SELECT * FROM reservations WHERE id = ?", (res_id,)).fetchone()
            body = reservation_json(row, now)
            body["idempotent_replay"] = False
            return jsonify(body), 200

        row = db.execute("SELECT * FROM reservations WHERE id = ? AND user_id = ?", (res_id, uid)).fetchone()
        if row is None:
            return err("Reservation not found", 404)  # also what a non-owner sees
        return err(f"Reservation is already {row['status']} and cannot be confirmed", 409)


@app.post("/api/reservations/<int:res_id>/cancel")
@auth_required
def cancel(res_id):
    db = get_db()
    uid = g.user["id"]
    now = time.time()
    with write_tx(db):
        sweep_expired(db, now)
        row = db.execute(
            "SELECT * FROM reservations WHERE id = ? AND user_id = ?", (res_id, uid)
        ).fetchone()
        if row is None:
            return err("Reservation not found", 404)
        cur = db.execute(
            "UPDATE reservations SET status = 'cancelled', updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status IN ('held', 'confirmed')",
            (now, res_id, uid),
        )
        if cur.rowcount != 1:
            return err(f"Reservation is already {row['status']}", 409)
        db.execute("UPDATE events SET available = available + ? WHERE id = ?", (row["seats"], row["event_id"]))
        row = db.execute("SELECT * FROM reservations WHERE id = ?", (res_id,)).fetchone()
    return jsonify(reservation_json(row, now))


@app.get("/api/my/reservations")
@auth_required
def my_reservations():
    db = get_db()
    sweep_if_needed(db)
    now = time.time()
    rows = db.execute(
        "SELECT r.*, e.title AS event_title FROM reservations r JOIN events e ON e.id = r.event_id "
        "WHERE r.user_id = ? ORDER BY r.id DESC",
        (g.user["id"],),
    ).fetchall()
    return jsonify({"reservations": [reservation_json(r, now) for r in rows], "server_time": now})


# --------------------------------------------------------------------------- misc
@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.errorhandler(404)
def not_found(_e):
    return err("Not found", 404)


@app.errorhandler(405)
def method_not_allowed(_e):
    return err("Method not allowed", 405)


@app.errorhandler(500)
def server_error(_e):
    return err("Internal server error", 500)


# --------------------------------------------------------------------------- background sweeper
def _sweeper_loop():
    while True:
        time.sleep(SWEEP_INTERVAL_SECONDS)
        conn = None
        try:
            conn = connect()
            with write_tx(conn):
                sweep_expired(conn, time.time())
        except Exception as exc:  # keep the thread alive
            print("sweeper error:", exc, flush=True)
        finally:
            if conn is not None:
                conn.close()


if SWEEP_INTERVAL_SECONDS > 0:
    threading.Thread(target=_sweeper_loop, daemon=True, name="hold-sweeper").start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
