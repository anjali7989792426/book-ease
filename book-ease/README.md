# BookEase

**BookEase** A secure online seat booking management system that provides real-time seat availability, temporary reservations, booking confirmation and cancellation while preventing duplicate bookings and overbooking.


## 🌐 Live Application

**Live Website:** https://book-ease-aumt.onrender.com

**Deployment Platform:** Render

The application is publicly accessible through the live website link.

## 🛠️ Technologies Used

- Python
- Flask
- SQLite
- HTML, CSS, JavaScript
- JWT Authentication
- Gunicorn
- Render (Deployment)

## ✨ Key Features

- User registration and login
- Organiser registration and event creation
- Live event seat availability
- Temporary seat holding with automatic expiration
- Booking confirmation
- Idempotent booking confirmation
- Reservation cancellation
- Personal booking history
- Server-side authentication and ownership verification
- Protection against overbooking

## 🚀 Run Locally

### 1. Clone the repository

```bash
git clone https://github.com/anjali7989792426/book-ease.git
cd book-ease
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Run the application

```bash
python app.py
```

Open your browser:

```text
http://localhost:8000
```

### 4. Run tests

```bash
pip install pytest
pytest -q
```

The test suite covers concurrency and booking safety scenarios.

## ⚙️ Environment Variables

The application supports the following environment variables:

| Variable | Default Value | Description |
|---|---|---|
| JWT_SECRET | Development secret | Secret key for JWT authentication |
| DB_PATH | ./booking.db | SQLite database location |
| HOLD_TTL_SECONDS | 120 | Duration of a temporary seat hold |
| MAX_SEATS_PER_HOLD | 10 | Maximum seats per hold |
| MAX_ACTIVE_HOLDS_PER_USER | 5 | Maximum active holds per user |
| SWEEP_INTERVAL_SECONDS | 5 | Interval for expired hold cleanup |

For production deployment, configure a strong random `JWT_SECRET`.

## ☁️ Deployment on Render

BookEase is deployed using **Render Web Services**.

### Deployment Configuration

| Setting | Value |
|---|---|
| Platform | Render |
| Service Type | Web Service |
| Runtime | Python |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn app:app --workers 2 --threads 8 --bind 0.0.0.0:$PORT --timeout 60` |

### Environment Variables on Render

Configure these variables in the Render dashboard:

| Key | Value |
|---|---|
| JWT_SECRET | A securely generated random secret |
| DB_PATH | `/tmp/booking.db` (temporary demo storage) |

**Database Note:** The application uses SQLite. Render's temporary filesystem does not guarantee database persistence across restarts or redeployments. For persistent storage, attach a paid persistent disk to the service, mount it at `/data`, and change `DB_PATH` to `/data/booking.db`.

### Live Deployment

The deployed application can be accessed here:

https://book-ease-aumt.onrender.com

## 🔐 Booking Safety and Reliability

### G1 – No Overselling

Seats are deducted using a guarded SQL UPDATE statement:

```sql
UPDATE events
SET available = available - :n
WHERE id = :id AND available >= :n;
```

The application checks the affected row count to ensure seats cannot be overbooked.

### G2 – Automatic Hold Expiration

Each temporary reservation has an expiration time. Expired holds are automatically released through background and request-based cleanup.

### G3 – Idempotent Confirmation

Booking confirmation uses an `Idempotency-Key` header and a database UNIQUE index to prevent duplicate confirmations.

### G4 – Reservation Ownership

Every reservation operation checks the authenticated user's ID. Users cannot access or modify another user's reservations.

## 📡 API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| POST | `/api/signup` | Register a user |
| POST | `/api/login` | Authenticate a user |
| GET | `/api/events` | View available events |
| POST | `/api/events` | Create an event (organiser only) |
| POST | `/api/events/:id/hold` | Temporarily hold seats |
| POST | `/api/reservations/:id/confirm` | Confirm a reservation |
| POST | `/api/reservations/:id/cancel` | Cancel a reservation |
| GET | `/api/my/reservations` | View personal reservations |
| GET | `/health` | Check application health |

All endpoints except signup and login require JWT authentication.

## ⚠️ Known Limitations

- SQLite supports one writer at a time.
- Persistent database storage requires a persistent disk on Render.
- Users can select the organiser role during registration.
- Login rate limiting is not currently implemented.
- Render free instances may spin down after inactivity, causing initial requests to take longer.

## 👨‍💻 Project Information

**Project Name:** BookEase – A secure online seat booking management system that provides real-time seat availability, temporary reservations, booking confirmation and cancellation while preventing duplicate bookings and overbooking.

**Backend:** Python Flask

**Database:** SQLite

**Hosting:** Render

**Live Website:** https://book-ease-aumt.onrender.com

---

**BookEase – Secure, Reliable and Efficient Event Booking.**
