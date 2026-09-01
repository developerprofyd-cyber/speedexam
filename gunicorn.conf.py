"""
Production process manager config.

Run with:  gunicorn -c gunicorn.conf.py app.main:app

Tuned for an 8 GB VPS shared with other apps. Each async UvicornWorker holds
one event loop and handles many concurrent connections, so you need far fewer
workers than the classic (2*cores)+1 rule. 3 workers ≈ 600-750 MB resident.
Override with the WEB_CONCURRENCY env var.
"""

import os

bind = os.getenv("BIND", "127.0.0.1:8000")
workers = int(os.getenv("WEB_CONCURRENCY", "3"))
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
