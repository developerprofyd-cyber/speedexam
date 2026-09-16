"""
Production process manager config.

Run with:  gunicorn -c gunicorn.conf.py app.main:app

Tuned for an 8 GB VPS shared with other apps. Each async UvicornWorker holds
one event loop and handles many concurrent connections, so you need far fewer
workers than the classic (2*cores)+1 rule — but ONLY as long as every request
handler actually yields (await) instead of blocking that event loop. bcrypt
password hashing/verification (login, signup, password reset) is CPU-bound
and is now offloaded via asyncio.to_thread, so it no longer stalls the whole
worker; before that fix, 3 workers could only serialize a handful of
logins/sec, which is what caused the load test to time out / crash under
concurrent traffic.

Defaults to one worker per core (min 3) — override with WEB_CONCURRENCY if
this VPS is shared with other apps and memory is tight (~200-250 MB/worker).
"""

import os

bind = os.getenv("BIND", "127.0.0.1:8000")
workers = int(os.getenv("WEB_CONCURRENCY", str(max(3, os.cpu_count() or 3))))
worker_class = "uvicorn.workers.UvicornWorker"

# Recycle workers periodically to cap memory growth from long-lived processes.
max_requests = 2000
max_requests_jitter = 200

timeout = 60            # kill a worker stuck for >60s
graceful_timeout = 30   # allow in-flight requests to finish on reload/stop
keepalive = 5

accesslog = "-"
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info")
proc_name = "questx-api"
