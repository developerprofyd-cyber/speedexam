# Load test — 5,000 concurrent students

Simulates the real quiz flow: `login → get quiz → start attempt → autosaves →
submit → leaderboard`, then holds each user in a light read loop so concurrency
stays at the target.

## 0. Install

```bash
cd backend/quiz-system-backend
venv\Scripts\activate            # Windows  (source venv/bin/activate on Linux)
pip install -r loadtest/requirements-loadtest.txt
```

## 1. Seed test data

Creates a throwaway quiz + an "everyone" assignment + N student accounts
(`loadtest+<i>@example.com`) and writes `loadtest/config.json`. Provide the
throwaway account password through `LOADTEST_PASSWORD` in the local `.env` or
with the `--password` command-line option; it is never stored in source code.
By default it creates 25 questions and embeds the first image found in
`loadtest/quiz_image` into every question. The image is sent as part of the
seed request, so the complete `loadtest` folder can be copied to another
machine without sharing local image paths with the API server.

The same password is reused by `SignupStudent` (below) to register brand-new
accounts through the real `/auth/student/register` endpoint, which enforces
a password policy — pick one with 8+ characters, an uppercase letter, a
lowercase letter and a digit, or every signup in the test will fail with a
422.

`config.json` is generated output and is intentionally excluded from git. If
the `loadtest` folder is copied to another machine, run the seed command there
to create it. The generated config contains quiz metadata only; set the test
password separately on that machine:

```powershell
$env:LOADTEST_PASSWORD = "<the same test password used during seeding>"
```

```bash
python -m loadtest.seed_loadtest --num 5000
```

Use `--questions N` to choose a different question count. The image must remain
in `loadtest/quiz_image` when seeding.

Seed **more** students than concurrent users (e.g. `--num 6000` for 5,000 users)
so users rarely collide on the same account. A student can only submit once —
after that the script drops them into the read loop.

## 2. Run

Point `--host` at the API base URL (no trailing slash). **Do not run this against
production** unless you mean it — it writes submissions, attempts and rankings.

**Deploy the concurrency fixes before a real 2500-user run.** A prior run at
this scale crashed the API; root cause was `verify_password`/`hash_password`
(bcrypt, ~200-300ms CPU-bound) being called directly inside `async def`
route handlers, which blocks that whole worker's event loop — with only 3
gunicorn workers, a burst of concurrent logins/signups serialized almost
everything else behind it until requests timed out and gunicorn killed the
worker. That's now fixed (bcrypt calls run via `asyncio.to_thread`), along
with raising the OS file-descriptor limit (was the 1024 default, nowhere
near enough sockets for 2500 concurrent connections + DB connections), the
Mongo client's pool size/timeouts (was unbounded 30s hangs on saturation),
and the gunicorn worker count (was hardcoded to 3 regardless of CPU count).
Deploy these before testing, or you'll just reproduce the same crash.

Ramp to 5,000 over ~25s, hold 15 min, use all CPU cores:

```bash
locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
       --users 5000 --spawn-rate 200 --run-time 15m --processes -1 \
       --headless --csv loadtest/report --html loadtest/report.html
```

Alternatively, run the shared runner from any directory after copying the
`loadtest` folder:

```powershell
.\loadtest\run.ps1 -Users 500 -HostUrl https://api.questxquiz.com -RunTime 10m
```

Interactive UI instead of `--headless`: drop the last three flags and open
http://localhost:8089.

### 2500-user production run

```bash
python -m loadtest.seed_loadtest --num 3000       # seed 20% more accounts than target users

locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
       --users 2500 --spawn-rate 100 --run-time 15m --processes -1 \
       --headless --csv loadtest/report --html loadtest/report.html
```

~10% of simulated users go through real `/auth/student/register` signup
instead of a pre-seeded login (`SignupJourney` — tune with `LT_SIGNUP_WEIGHT`
/ `LT_LOGIN_WEIGHT`, or set `LT_SIGNUP_WEIGHT=0` to disable). Each signup
sends a real OTP email — check with your email provider first if 250 extra
transactional emails in a few minutes is a problem, and see step 4 to clean
up the accounts it creates afterwards.

**Before running this against production**, note the global rate limiter
(`RATE_LIMIT`, default `120/minute` per source IP — `app/core/config.py`):
running from a single VPS, every simulated user shares that VPS's IP, so
you'll hit 429s almost immediately and the run will mostly measure the rate
limiter, not the app. Either run Locust from several boxes in distributed
mode (each gets its own IP — see below), or temporarily raise `RATE_LIMIT`
in the API's `.env` for the duration of the test and restart it (`pm2
restart questx-backend`), then set it back afterwards.

### 500-user run (single machine)

Comfortably fits on one box — no distributed mode needed.

```bash
python -m loadtest.seed_loadtest --num 600 --password '<test-password>'   # seed 20% more accounts than target users

locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
       --users 500 --spawn-rate 50 --run-time 10m --processes -1 \
       --headless --csv loadtest/report --html loadtest/report.html
```

**Windows PowerShell** (`\` line continuation is bash-only — PowerShell needs
a backtick `` ` `` or one line):

```powershell
$env:LOADTEST_PASSWORD = "<test-password>"
python -m loadtest.seed_loadtest --num 600

locust -f loadtest/locustfile.py --host https://api.questxquiz.com `
       --users 500 --spawn-rate 50 --run-time 10m `
       --headless --csv loadtest/report --html loadtest/report.html
```

`--processes -1` (multi-core) isn't supported by Locust on native Windows —
only under WSL. A single Python process is gevent-based and I/O-bound, so it
handles 500 users fine; if you need multi-core on Windows, run this inside
WSL instead.

Same rate-limiter caveat as above applies: from a single machine, all 500
simulated users share one source IP, so raise `RATE_LIMIT` in the API's
`.env` (or run distributed) or you'll mostly measure 429s.

### "Everyone submits at the same second" spike

```bash
LT_THINK_MIN=0 LT_THINK_MAX=1 LT_AUTOSAVES=3 \
locust -f loadtest/locustfile.py --host <URL> \
       --users 5000 --spawn-rate 1000 --run-time 5m --processes -1 --headless
```

### One machine can't do 5,000 alone

A single box realistically drives 500–1,500 users. `--processes -1` uses all
cores on one machine. For real 5,000 use distributed mode across 2–4 boxes:

```bash
# controller
locust -f loadtest/locustfile.py --master --host <URL> \
       --users 5000 --spawn-rate 200 --run-time 15m --headless
# each worker box (needs config.json + the same code)
locust -f loadtest/locustfile.py --worker --master-host <controller-ip> --processes -1
```

## 3. Read the results

Per-step stats (names are prefixed `00 signup` … `07 dashboard`):

| Watch | Healthy | Trouble |
|---|---|---|
| `05 submit` p95 | < 300 ms, flat as users climb | climbs with user count → ranking still on the request path |
| `05 submit` failures | ~0 (400s are fine) | 5xx / timeouts → worker pool exhausted |
| `01 login` p95 | < 800 ms | spikes hard → bcrypt saturating CPU; add gunicorn workers |
| `00 signup` / `01b signup-login` p95 | < 1s | high/failing → registration path (email send, bcrypt hash) saturated |
| `03 start attempt` p95 | < 200 ms | high → check `quiz_attempts` index / Mongo latency |
| `06 leaderboard` p95 | < 150 ms | high → add caching for rankings reads |
| RPS total | scales with users | plateaus while latency rises → found the ceiling |

Also watch **on the API box**: CPU, memory, `pm2 logs` for tracebacks, and how
many uvicorn workers are actually running. On the **DB box**: `mongostat`,
connections, and slow-query log.

After a spike run, confirm rankings converged:

```bash
curl "<URL>/rankings/<quiz_id>/global" | python -m json.tool | head
```

## 4. Clean up

```bash
python -m loadtest.cleanup_loadtest          # dry run
python -m loadtest.cleanup_loadtest --yes    # delete test users/quiz/attempts/submissions/rankings
```

To re-run the test from scratch, clean up and re-seed (or just delete the
`submissions` / `quiz_attempts` for `loadtest-*` students to let them submit again).
