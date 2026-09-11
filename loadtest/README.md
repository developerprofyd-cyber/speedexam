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

```bash
python -m loadtest.seed_loadtest --num 5000
```

Seed **more** students than concurrent users (e.g. `--num 6000` for 5,000 users)
so users rarely collide on the same account. A student can only submit once —
after that the script drops them into the read loop.

## 2. Run

Point `--host` at the API base URL (no trailing slash). **Do not run this against
production** unless you mean it — it writes submissions, attempts and rankings.

Ramp to 5,000 over ~25s, hold 15 min, use all CPU cores:

```bash
locust -f loadtest/locustfile.py --host https://api.questxquiz.com \
       --users 5000 --spawn-rate 200 --run-time 15m --processes -1 \
       --headless --csv loadtest/report --html loadtest/report.html
```

Interactive UI instead of `--headless`: drop the last three flags and open
http://localhost:8089.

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

Per-step stats (names are prefixed `01 login` … `07 dashboard`):

| Watch | Healthy | Trouble |
|---|---|---|
| `05 submit` p95 | < 300 ms, flat as users climb | climbs with user count → ranking still on the request path |
| `05 submit` failures | ~0 (400s are fine) | 5xx / timeouts → worker pool exhausted |
| `01 login` p95 | < 800 ms | spikes hard → bcrypt saturating CPU; add workers / a login cache |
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
