# SeatHold - limited-capacity event booking

Flask + SQLite backend with a small single-page UI. Users sign up, browse events with live
availability, **hold** seats for a short TTL, **confirm** (idempotently) or **cancel**, and see their
own holds/bookings. Organisers create events with a fixed capacity.

Live app: `<PASTE DEPLOYED URL HERE>`

## Run locally

```bash
pip install -r requirements.txt
python app.py                  # http://localhost:8000
pip install pytest && pytest -q   # 15 concurrency / gate tests against a real server
```

| Env var | Default | Meaning |
|---|---|---|
| `JWT_SECRET` | dev value | **Set a long random value in production** |
| `DB_PATH` | `./booking.db` | SQLite file (put it on a persistent disk) |
| `HOLD_TTL_SECONDS` | `120` | How long a hold lasts |
| `MAX_SEATS_PER_HOLD` | `10` | Max seats in one hold |
| `MAX_ACTIVE_HOLDS_PER_USER` | `5` | Anti-hoarding: live holds per user |
| `SWEEP_INTERVAL_SECONDS` | `5` | Background expiry sweep (0 disables; lazy sweep still runs) |

## How each hard gate is guaranteed

**G1 - no oversell (database guarantee).** Seats are taken with a single guarded statement:

```sql
UPDATE events SET available = available - :n WHERE id = :id AND available >= :n
```

and the code proceeds only if `rowcount == 1`. There is no "read, check in Python, then write"
window. On top of that, the `events` table has `CHECK (available >= 0 AND available <= capacity)`,
so even a buggy code path cannot oversell or over-release - the database rejects it. Writes run in
`BEGIN IMMEDIATE` transactions, so concurrent writers queue on the database lock.
Invariant verified by the tests after every scenario: `available + seats in held/confirmed == capacity`.

**G2 - TTL release.** Each hold stores `expires_at`. Expired holds are swept by (a) a background
thread and (b) lazily at the start of every request that reads or changes inventory. The sweep flips
`held -> expired` with `UPDATE ... WHERE status='held'` and gives seats back only if that update
changed a row, so seats can never be returned twice. Confirm also checks `expires_at > now` inside its
own UPDATE, so a late confirm fails regardless of sweeper timing.

**G3 - idempotent confirm.** `POST /api/reservations/:id/confirm` requires an `Idempotency-Key`
header. A partial `UNIQUE (user_id, confirm_key)` index guarantees one key maps to one reservation.
Replays return the same booking (`idempotent_replay: true`); reusing a key on a different
reservation returns 409. The UI generates one key per hold and reuses it on every retry.

**G4 - ownership on the server.** Every reservation read/update includes `user_id = <id from the JWT>`.
Another user's reservation returns 404 (it does not reveal that the id exists). Creating events
requires the `organiser` role, checked server-side.

## API

| Method | Path | Notes |
|---|---|---|
| POST | `/api/signup` | `{email, password(>=8), role: user|organiser}` -> token |
| POST | `/api/login` | -> token |
| GET | `/api/events` | live availability |
| POST | `/api/events` | organiser only: `{title, capacity, description?, starts_at?}` |
| POST | `/api/events/:id/hold` | `{seats}` -> 201 held (with `expires_at`, `seconds_left`) or 409 |
| POST | `/api/reservations/:id/confirm` | header `Idempotency-Key` |
| POST | `/api/reservations/:id/cancel` | held or confirmed -> seats released |
| GET | `/api/my/reservations` | caller's own holds and bookings only |

All except signup/login need `Authorization: Bearer <token>`.

## Deploying

SQLite lives in a file, so the host needs a **persistent disk**; otherwise data resets whenever the
instance restarts. Options:

- **Railway / Fly.io / Render (paid disk):** deploy this repo (Procfile or Dockerfile), attach a volume
  mounted at `/data`, set `DB_PATH=/data/booking.db` and `JWT_SECRET=<random>`.
- Free tiers without a disk: the app works but data is lost on restart - fine for a quick demo, risky
  for the evaluation window. Prefer a host with a volume.

Run with several workers/threads (`Procfile`). Do **not** use `--preload` (the sweeper thread must
start inside each worker).

## Known limits (honest notes)

- SQLite allows one writer at a time. That is exactly what makes the locking simple and correct, and
  is plenty for hundreds of bookings/second on one node. To scale out, move to Postgres: the same
  guarded `UPDATE ... WHERE available >= n` (or `SELECT ... FOR UPDATE`) pattern carries over.
- Anyone can self-select the `organiser` role at signup (kept simple for the challenge).
- No rate limiting on login.

