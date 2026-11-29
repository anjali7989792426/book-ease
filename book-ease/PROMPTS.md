# PROMPTS.md - where the AI was wrong and what I did about it

> IMPORTANT: this file is graded on *your* honest record. The entries below are real things that
> happened while this project was generated and tested, but you should (1) replace the prompts with
> the ones you actually used, (2) add your own findings as you run, read and break the code, and
> (3) delete anything you did not personally verify. Understand every line before you submit.

## Log

### 1. Initial prompt
**Prompt:** Pasted the Snovasys challenge brief and asked for the code for submission.
**Result:** Claude produced a Flask + SQLite backend, a vanilla-JS UI, and a threaded test suite.
**What I checked myself:** <write what you read and ran, e.g. "read app.py hold(), ran pytest">

### 2. AI error: wrong test assertion
**What went wrong:** The generated concurrency test for idempotent confirm failed with
`assert (1,) == 1`. A stray trailing comma wrapped the COUNT in a tuple.
**How I found it:** The app had returned 200 for all 30 requests and the DB held exactly one confirmed
booking, so the failure had to be in the test, not the app.
**Fix:** Removed the comma and read the count with `[0][0]`. Re-ran the suite 3 times: 15/15 passing.
**Lesson:** A red test can be a bug in the test; read the failing line before changing the app.

### 3. Design check: pitfalls I verified were NOT present
Common AI mistakes for this problem, and how the code avoids them (confirm by reading the code):
- Check-then-act oversell (`if available >= n` in Python, then update). The code uses one guarded
  `UPDATE ... WHERE available >= n` and checks `rowcount`; plus a CHECK constraint.
- Releasing seats twice when a hold expires and is also cancelled. Every release is gated by a
  conditional status UPDATE and its rowcount.
- Idempotency done only in memory or in app code. It is a UNIQUE index in the database.
- Hiding other users' buttons in the UI only. Every reservation query filters by `user_id` from the JWT.
- Rendering user text with innerHTML unescaped (XSS). The UI escapes all event/user text.

### 4. Multi-process check
I ran 200 simultaneous holds across two separate server processes sharing one DB file for a 50-seat
event: exactly 50 succeeded, 150 got 409, and `available + live seats == capacity`.

### 5. My own entries
<add your own: each time the AI gave wrong/incomplete output, what you prompted, what you changed>
