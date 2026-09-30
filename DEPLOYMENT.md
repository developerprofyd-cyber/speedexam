# QuestX API — VPS deployment

Target: one 8 GB / 100 GB VPS, shared with other apps.
App path: `/var/www/questxbackend/quiz-system-backend`

---

## 0. Nothing is required for the first deploy

The code deploys and runs with **no extra setup** — Redis is optional (off by
default), and if `nh3` or `redis` somehow fail to `pip install`, the app still
boots (sanitiser falls back to stdlib, cache becomes a no-op). Sections 1–5
below are hardening / performance steps you can do at your own pace.

---

## 1. Install Redis (optional — response cache + shared rate-limit + shared lock)

```bash
sudo apt update && sudo apt install -y redis-server
```

Then add `REDIS_URL=redis://127.0.0.1:6379/0` to `.env` (section 3) and reload.
Until you do, `REDIS_URL` is blank and Redis is never contacted. If it's set but
Redis is down, the app pings once at startup, logs a warning, and disables the
cache for that process — no crash, no per-request hang.

Edit `/etc/redis/redis.conf`:

```
bind 127.0.0.1 ::1          # localhost only — never expose Redis
maxmemory 384mb             # generous for this app; other apps get the rest
maxmemory-policy allkeys-lru
appendonly no               # cache only — no need to persist
```

```bash
sudo systemctl enable --now redis-server
redis-cli ping        # -> PONG
```

If another app already runs Redis, reuse it and just pick a spare DB number:
put `REDIS_URL=redis://127.0.0.1:6379/3` in `.env` (any unused 0-15).

---

## 2. Lock down MongoDB

If your `MONGO_URL` uses a raw public IP on port 27017 with no TLS, the database
is reachable from the internet. Do at least one of:

```bash
# A) firewall the port to only the app server
sudo ufw allow from <APP_SERVER_IP> to any port 27017
sudo ufw deny 27017

# B) if Mongo runs on THIS box, bind it to localhost
#    /etc/mongod.conf ->  net: { bindIp: 127.0.0.1 }
#    then point MONGO_URL at 127.0.0.1 with an authSource

# C) enable TLS + use a `mongodb+srv://` / TLS connection string
```

Also confirm Mongo has auth enabled (`security.authorization: enabled`) and that
the connection string is only ever kept in `.env` (never committed).

---

## 3. Environment variables

Everything has a safe default. Add to `.env` only what you want to change:

```
# ENVIRONMENT=production            # tightens CORS + hides /docs
# ALLOWED_ORIGINS=https://questxquiz.com
# RATE_LIMIT=120/minute             # per-IP; this is the default
# WEB_CONCURRENCY=3                 # only read by gunicorn (section 4)
# REDIS_URL=redis://127.0.0.1:6379/0  # only after `apt install redis-server`
# S3_OBJECT_ACL=                    # required for AWS buckets with ACLs disabled
```

Configure the object storage variables used by image uploads (`S3_BUCKET_NAME`,
credentials, and either `S3_PUBLIC_BASE_URL` or the provider region). The
default `S3_OBJECT_ACL=public-read` is suitable for DigitalOcean Spaces. For an
AWS S3 bucket with Object Ownership set to **Bucket owner enforced**, set
`S3_OBJECT_ACL=` so uploads do not send the rejected ACL header. The bucket
must then expose the image objects through its bucket policy or CloudFront.

Omit `REDIS_URL` entirely and the cache / shared rate-limit / shared lock are
simply off — the app runs per-worker with a Mongo lock instead.

### Chapter video delivery

The uploader works without CDN and then publishes direct Spaces origin URLs.
To enable CDN later, enable it for the bucket in the DigitalOcean control panel
and set `S3_PUBLIC_BASE_URL` in `.env` to its edge hostname, for example
`https://<bucket>.<region>.cdn.digitaloceanspaces.com`. Rerun the uploader to
replace the URLs in the frontend manifest with CDN URLs. The Spaces CDN serves
from nearby edge points of presence; it does not let you select individual
countries. The storyline player reads the URLs from
`frontend/quiz-system-frontend/lib/chapter-videos.json` and does not preload
video data before playback.

Run from the workspace root:

```bash
python backend/quiz-system-backend/scripts/upload_chapter_videos.py --dry-run
python backend/quiz-system-backend/scripts/upload_chapter_videos.py
```

The script uploads chapters 1-8 to stable `chapter-videos/chapter-N.mp4` keys
and writes the resulting URLs into the frontend manifest. The current source
videos total about 829 MB; use an H.264/AAC transcode or adaptive HLS renditions
if startup time or mobile data usage is a concern.

---

## 4. Web workers (gunicorn)

`run.py` (single uvicorn worker, `reload=True`) is **dev only**. Production runs
gunicorn with `gunicorn.conf.py` — 3 async `UvicornWorker`s.

**Why 3:** each worker is one event loop handling many concurrent connections,
so you need far fewer than the CPU-bound `(2*cores)+1` rule. 3 workers ≈
600–750 MB resident, leaving ~7 GB for Redis, Mongo (if local) and your other
apps. Bump `WEB_CONCURRENCY` later if CPU is the bottleneck under load testing.

### Option A — keep PM2 (matches current setup)

One time, on the VPS:

```bash
cd /var/www/questxbackend/quiz-system-backend
git pull
source venv/bin/activate && pip install -r requirements.txt
pm2 delete questx-backend                       # remove the old uvicorn process
pm2 start deploy/ecosystem.config.js            # starts gunicorn
pm2 save
```

After that the GitHub Action's `pm2 reload questx-backend` does zero-downtime
reloads on every push.

### Option B — systemd

```bash
sudo cp deploy/questx-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now questx-api
sudo systemctl reload questx-api                # graceful reload
```

---

## 5. nginx + TLS

```bash
sudo cp deploy/nginx.conf.example /etc/nginx/sites-available/questx-api
sudo ln -s /etc/nginx/sites-available/questx-api /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d api.questxquiz.com
```

`client_max_body_size 12m` is already in the config for blog image uploads.
The rate limiter needs the real client IP — the config forwards
`X-Forwarded-For`, and `get_remote_address` reads it.

---

## 6. Verify

```bash
curl -s https://api.questxquiz.com/health
# {"status":"healthy","redis":true}

# rate limiter (default 120/min) — expect some 429s
for i in $(seq 1 140); do curl -s -o /dev/null -w "%{http_code} " https://api.questxquiz.com/; done

# workers
pm2 describe questx-backend      # or: systemctl status questx-api
```

---

## 7. Background schedulers (automatic, nothing to configure)

The API runs two in-process loops (they self-elect one worker via a Redis /
Mongo lock, so running 3 workers is fine):

| loop | interval | does |
|---|---|---|
| ranking sweep | 10 min | catches up any rankings that fell behind |
| blog publisher | 1 min | flips `scheduled` posts to `published` when their time arrives |

No cron needed. On deploy they also run once at startup.

---

## 8. First deploy after this change — run the migrations

The GitHub Action now runs these automatically, but for the first manual deploy:

```bash
source venv/bin/activate
python -m scripts.create_indexes          # DB indexes (idempotent)
python -m scripts.migrate_blogs_html --apply   # old plain-text posts -> HTML
```

---

## Frontend

The Next.js app is unchanged operationally. Its server components fetch the API
via `NEXT_PUBLIC_API_URL` — keep that pointing at `http://127.0.0.1:8000`
(same box) or `https://api.questxquiz.com`. Rebuild + reload as before:

```bash
cd /var/www/myfrontend && git pull && npm install && npx next build && pm2 reload frontend
```
