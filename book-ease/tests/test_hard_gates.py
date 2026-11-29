"""
End-to-end tests for the four hard gates, run against a REAL server process with real
concurrent HTTP requests (not mocks).

    pip install pytest
    pytest -q tests/test_hard_gates.py
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TTL = 3


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def server():
    port = free_port()
    db_path = os.path.join(tempfile.mkdtemp(), "test.db")
    env = dict(
        os.environ,
        DB_PATH=db_path,
        HOLD_TTL_SECONDS=str(TTL),
        SWEEP_INTERVAL_SECONDS="1",
        MAX_ACTIVE_HOLDS_PER_USER="3",
        JWT_SECRET="test-secret",
        PORT=str(port),
    )
    code = (
        "from werkzeug.serving import make_server; import app;"
        f"make_server('127.0.0.1', {port}, app.app, threaded=True, request_handler=None).serve_forever()"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("server did not start")
    yield {"base": base, "db": db_path}
    proc.terminate()
    proc.wait(timeout=5)


def call(base, method, path, body=None, token=None, headers=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def signup(base, role="user"):
    email = f"{uuid.uuid4().hex[:10]}@test.dev"
    status, data = call(base, "POST", "/api/signup", {"email": email, "password": "password123", "role": role})
    assert status == 201, data
    return data["token"]


def make_event(base, organiser_token, capacity):
    status, data = call(base, "POST", "/api/events", {"title": "Gig", "capacity": capacity}, organiser_token)
    assert status == 201, data
    return data["id"]


def db_rows(server, sql, args=()):
    conn = sqlite3.connect(server["db"])
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def assert_inventory_invariant(server, event_id):
    """available + seats in held/confirmed reservations == capacity, and never negative."""
    cap, avail = db_rows(server, "SELECT capacity, available FROM events WHERE id=?", (event_id,))[0]
    (live,) = db_rows(
        server,
        "SELECT COALESCE(SUM(seats),0) FROM reservations WHERE event_id=? AND status IN ('held','confirmed')",
        (event_id,),
    )[0]
    assert avail >= 0
    assert avail + live == cap, f"capacity {cap} != available {avail} + live {live}"


# ------------------------------------------------------------------ G1
def test_g1_no_oversell_single_seat_holds(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 20)
    with ThreadPoolExecutor(max_workers=60) as ex:
        tokens = list(ex.map(lambda _: signup(base), range(60)))

    barrier = threading.Barrier(60)

    def attempt(tok):
        barrier.wait()
        return call(base, "POST", f"/api/events/{eid}/hold", {"seats": 1}, tok)[0]

    with ThreadPoolExecutor(max_workers=60) as ex:
        codes = list(ex.map(attempt, tokens))
    assert codes.count(201) == 20, codes
    assert codes.count(409) == 40, codes
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 0
    assert_inventory_invariant(server, eid)


def test_g1_no_oversell_multi_seat_holds(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 10)
    with ThreadPoolExecutor(max_workers=30) as ex:
        tokens = list(ex.map(lambda _: signup(base), range(30)))
    barrier = threading.Barrier(30)

    def attempt(tok):
        barrier.wait()
        return call(base, "POST", f"/api/events/{eid}/hold", {"seats": 3}, tok)[0]

    with ThreadPoolExecutor(max_workers=30) as ex:
        codes = list(ex.map(attempt, tokens))
    assert codes.count(201) == 3, codes          # 3 x 3 = 9 seats, 1 left over
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 1
    assert_inventory_invariant(server, eid)


def test_g1_database_itself_refuses_oversell(server):
    """Even bypassing the app, the CHECK constraint stops available going negative."""
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 5)
    conn = sqlite3.connect(server["db"])
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE events SET available = available - 6 WHERE id = ?", (eid,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE events SET available = available + 1 WHERE id = ?", (eid,))
    conn.close()


def test_g1_invalid_seat_counts_rejected(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 5)
    user = signup(base)
    for bad in (0, -1, 11, "2", 1.5, None, True):
        status, _ = call(base, "POST", f"/api/events/{eid}/hold", {"seats": bad}, user)
        assert status == 400, bad


# ------------------------------------------------------------------ G2
def test_g2_hold_expires_and_releases_seats(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 5)
    user = signup(base)
    status, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 5}, user)
    assert status == 201
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 0

    time.sleep(TTL + 2.5)  # TTL + a couple of sweeper ticks

    # Proven straight from the database, without any API read triggering a lazy sweep:
    assert db_rows(server, "SELECT status FROM reservations WHERE id=?", (hold["id"],))[0][0] == "expired"
    assert db_rows(server, "SELECT available FROM events WHERE id=?", (eid,))[0][0] == 5
    # An expired hold can no longer be confirmed...
    status, _ = call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=user,
                     headers={"Idempotency-Key": "k-expired"})
    assert status == 409
    # ...and the seats are bookable again.
    other = signup(base)
    assert call(base, "POST", f"/api/events/{eid}/hold", {"seats": 5}, other)[0] == 201
    assert_inventory_invariant(server, eid)


def test_g2_confirm_after_ttl_fails_even_before_sweeper_runs(server):
    """The confirm UPDATE itself checks expires_at, so it doesn't depend on sweeper timing."""
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 2)
    user = signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 1}, user)
    conn = sqlite3.connect(server["db"])
    conn.execute("UPDATE reservations SET expires_at = ? WHERE id = ?", (time.time() - 1, hold["id"]))
    conn.commit()
    conn.close()
    status, _ = call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=user,
                     headers={"Idempotency-Key": "late"})
    assert status == 409
    assert_inventory_invariant(server, eid)


def test_g2_confirmed_booking_does_not_expire(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 3)
    user = signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 2}, user)
    assert call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=user,
                headers={"Idempotency-Key": "keep"})[0] == 200
    time.sleep(TTL + 2.5)
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 1
    assert_inventory_invariant(server, eid)


# ------------------------------------------------------------------ G3
def test_g3_concurrent_confirm_same_key_gives_one_booking(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 10)
    user = signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 2}, user)
    key = "retry-" + uuid.uuid4().hex
    barrier = threading.Barrier(30)

    def attempt(_):
        barrier.wait()
        return call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=user,
                    headers={"Idempotency-Key": key})

    with ThreadPoolExecutor(max_workers=30) as ex:
        results = list(ex.map(attempt, range(30)))
    assert all(s == 200 for s, _ in results), [s for s, _ in results]
    assert {b["id"] for _, b in results} == {hold["id"]}
    assert sum(1 for _, b in results if not b["idempotent_replay"]) == 1
    confirmed = db_rows(server, "SELECT COUNT(*) FROM reservations WHERE event_id=? AND status='confirmed'", (eid,))[0][0]
    assert confirmed == 1
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 8
    assert_inventory_invariant(server, eid)


def test_g3_key_rules(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 10)
    user = signup(base)
    _, h1 = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 1}, user)
    _, h2 = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 1}, user)
    # key is mandatory
    assert call(base, "POST", f"/api/reservations/{h1['id']}/confirm", token=user)[0] == 400
    assert call(base, "POST", f"/api/reservations/{h1['id']}/confirm", token=user,
                headers={"Idempotency-Key": "A"})[0] == 200
    # same key, same reservation -> replay
    s, b = call(base, "POST", f"/api/reservations/{h1['id']}/confirm", token=user, headers={"Idempotency-Key": "A"})
    assert s == 200 and b["idempotent_replay"] is True
    # same key reused for a different reservation -> refused, h2 untouched
    assert call(base, "POST", f"/api/reservations/{h2['id']}/confirm", token=user,
                headers={"Idempotency-Key": "A"})[0] == 409
    assert db_rows(server, "SELECT status FROM reservations WHERE id=?", (h2["id"],))[0][0] == "held"
    # a different user may use the same key string independently
    assert_inventory_invariant(server, eid)


# ------------------------------------------------------------------ G4
def test_g4_ownership_enforced_on_server(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 10)
    alice, mallory = signup(base), signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 2}, alice)

    assert call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=mallory,
                headers={"Idempotency-Key": "steal"})[0] == 404
    assert call(base, "POST", f"/api/reservations/{hold['id']}/cancel", token=mallory)[0] == 404
    assert db_rows(server, "SELECT status FROM reservations WHERE id=?", (hold["id"],))[0][0] == "held"

    assert call(base, "POST", f"/api/reservations/{hold['id']}/confirm", token=alice,
                headers={"Idempotency-Key": "mine"})[0] == 200
    assert call(base, "POST", f"/api/reservations/{hold['id']}/cancel", token=mallory)[0] == 404
    assert db_rows(server, "SELECT status FROM reservations WHERE id=?", (hold["id"],))[0][0] == "confirmed"

    # mallory cannot see alice's reservations
    assert call(base, "GET", "/api/my/reservations", token=mallory)[1]["reservations"] == []
    assert len(call(base, "GET", "/api/my/reservations", token=alice)[1]["reservations"]) == 1
    assert_inventory_invariant(server, eid)


def test_g4_auth_and_roles(server):
    base = server["base"]
    assert call(base, "GET", "/api/events")[0] == 401
    assert call(base, "GET", "/api/events", token="not.a.jwt")[0] == 401
    user = signup(base)
    assert call(base, "POST", "/api/events", {"title": "x", "capacity": 5}, user)[0] == 403


# ------------------------------------------------------------------ cancel / misc behaviour
def test_cancel_releases_once_only(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 4)
    user = signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 3}, user)
    assert call(base, "POST", f"/api/reservations/{hold['id']}/cancel", token=user)[0] == 200
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 4
    # double cancel must not inflate inventory
    assert call(base, "POST", f"/api/reservations/{hold['id']}/cancel", token=user)[0] == 409
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 4

    # cancelling a confirmed booking also returns seats
    _, h2 = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 2}, user)
    call(base, "POST", f"/api/reservations/{h2['id']}/confirm", token=user, headers={"Idempotency-Key": "c1"})
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 2
    assert call(base, "POST", f"/api/reservations/{h2['id']}/cancel", token=user)[0] == 200
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 4
    assert_inventory_invariant(server, eid)


def test_concurrent_cancel_releases_once(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 6)
    user = signup(base)
    _, hold = call(base, "POST", f"/api/events/{eid}/hold", {"seats": 4}, user)
    barrier = threading.Barrier(20)

    def attempt(_):
        barrier.wait()
        return call(base, "POST", f"/api/reservations/{hold['id']}/cancel", token=user)[0]

    with ThreadPoolExecutor(max_workers=20) as ex:
        codes = list(ex.map(attempt, range(20)))
    assert codes.count(200) == 1
    assert call(base, "GET", f"/api/events/{eid}", token=org)[1]["available"] == 6
    assert_inventory_invariant(server, eid)


def test_active_hold_limit_prevents_hoarding(server):
    base = server["base"]
    org = signup(base, "organiser")
    eid = make_event(base, org, 50)
    user = signup(base)
    codes = [call(base, "POST", f"/api/events/{eid}/hold", {"seats": 1}, user)[0] for _ in range(5)]
    assert codes == [201, 201, 201, 429, 429]  # server started with MAX_ACTIVE_HOLDS_PER_USER=3


def test_signup_login_validation(server):
    base = server["base"]
    assert call(base, "POST", "/api/signup", {"email": "bad", "password": "password123"})[0] == 400
    assert call(base, "POST", "/api/signup", {"email": "a@b.co", "password": "short"})[0] == 400
    assert call(base, "POST", "/api/signup", {"email": "z@b.co", "password": "password123", "role": "admin"})[0] == 400
    assert call(base, "POST", "/api/signup", {"email": "dup@b.co", "password": "password123"})[0] == 201
    assert call(base, "POST", "/api/signup", {"email": "DUP@b.co", "password": "password123"})[0] == 409
    assert call(base, "POST", "/api/login", {"email": "dup@b.co", "password": "password123"})[0] == 200
    assert call(base, "POST", "/api/login", {"email": "dup@b.co", "password": "wrong-pass"})[0] == 401
