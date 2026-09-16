#!/usr/bin/env bash
#
# deploy/vps-setup.sh — idempotent environment setup for the QuestX API.
#
#   bash deploy/vps-setup.sh          # run by the GitHub Action on every push
#   sudo bash deploy/vps-setup.sh     # run once by hand to also install Redis
#
# Safe to run repeatedly. Steps that need root (installing Redis, editing nginx)
# are skipped with a note when passwordless sudo isn't available — the app runs
# fine without them.

set -u

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
VENV="$APP_DIR/venv"
PY="$VENV/bin/python"
PIP="$VENV/bin/pip"

log()  { printf '\n\033[1;36m▸ %s\033[0m\n' "$*"; }
ok()   { printf '  \033[1;32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[1;33m! %s\033[0m\n' "$*"; }
have_sudo() { command -v sudo >/dev/null && sudo -n true 2>/dev/null; }

# ── 1. Python venv + requirements ───────────────────────────────────────────
log "Python requirements"
if [ ! -x "$PY" ]; then
  warn "no venv at $VENV — creating one"
  python3 -m venv "$VENV"
fi
"$PIP" install -q --upgrade pip
"$PIP" install -q -r requirements.txt
"$PY" - <<'EOF'
import importlib
for m in ("fastapi", "nh3", "redis", "gunicorn"):
    importlib.import_module(m)
print("  \033[1;32m✓\033[0m deps OK (fastapi, nh3, redis, gunicorn)")
EOF

# ── 2. Redis (optional — needs root) ────────────────────────────────────────
log "Redis"
if ! command -v redis-cli >/dev/null; then
  if have_sudo; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq redis-server
  else
    warn "not installed and no passwordless sudo — run once by hand:"
    warn "    sudo bash deploy/vps-setup.sh"
    warn "the API works without Redis (caching just stays off)"
  fi
fi

# Apply/verify the memory tuning every run — must not be skipped just because
# Redis was already running (e.g. installed by hand before this script
# existed): that left maxmemory unset (0 = unbounded) with no eviction policy
# indefinitely, since "already running" used to short-circuit this whole step.
if command -v redis-cli >/dev/null; then
  if have_sudo; then
    if ! grep -q "QuestX cache tuning" /etc/redis/redis.conf 2>/dev/null; then
      sudo tee -a /etc/redis/redis.conf >/dev/null <<'EOF'

# QuestX cache tuning
maxmemory 384mb
maxmemory-policy allkeys-lru
EOF
      sudo systemctl restart redis-server
    fi
    sudo systemctl enable --now redis-server >/dev/null 2>&1 || true
  fi
  if redis-cli ping >/dev/null 2>&1; then
    ok "running (maxmemory=$(redis-cli CONFIG GET maxmemory | tail -1) bytes, policy=$(redis-cli CONFIG GET maxmemory-policy | tail -1))"
  else
    warn "installed but not responding — check: sudo systemctl status redis-server"
  fi
fi

# ── 3. .env — append missing keys only, never overwrite ─────────────────────
log ".env"
touch .env
ensure_env() { grep -qE "^${1}=" .env || { echo "${1}=${2}" >> .env; ok "added ${1}"; }; }
ensure_env ENVIRONMENT production
if redis-cli ping >/dev/null 2>&1; then
  ensure_env REDIS_URL redis://127.0.0.1:6379/0
else
  grep -qE "^REDIS_URL=" .env || ok "REDIS_URL left unset (Redis off)"
fi

# ── 4. DB indexes + blog migration (both idempotent) ───────────────────────
log "Database indexes + migrations"
"$PY" -m scripts.create_indexes || warn "index step failed (non-fatal)"
"$PY" -m scripts.migrate_blogs_html --apply || warn "blog migration failed (non-fatal)"

# ── 4.5. File descriptor limits ─────────────────────────────────────────────
# Default nofile (1024) caps concurrent sockets well below what a load test
# (or a real traffic spike) needs across gunicorn workers + their DB
# connections. Raise system-wide, and patch pm2's own systemd unit if
# `pm2 startup` created one — otherwise pm2 (and everything it spawns)
# inherits the old 1024 limit regardless of what's set here.
log "File descriptor limits"
if have_sudo; then
  if [ ! -f /etc/security/limits.d/99-questx.conf ]; then
    sudo tee /etc/security/limits.d/99-questx.conf >/dev/null <<'EOF'
* soft nofile 65535
* hard nofile 65535
EOF
    ok "raised nofile to 65535 (takes effect on next login/service restart)"
  else
    ok "nofile limit already configured"
  fi
  PM2_UNIT="$(systemctl list-unit-files 2>/dev/null | awk '/^pm2-/{print $1}' | head -1)"
  if [ -n "${PM2_UNIT}" ]; then
    if ! sudo systemctl show "$PM2_UNIT" -p LimitNOFILE 2>/dev/null | grep -q 'LimitNOFILE=65535'; then
      sudo mkdir -p "/etc/systemd/system/${PM2_UNIT}.d"
      sudo tee "/etc/systemd/system/${PM2_UNIT}.d/limits.conf" >/dev/null <<'EOF'
[Service]
LimitNOFILE=65535
EOF
      sudo systemctl daemon-reload
      sudo systemctl restart "$PM2_UNIT"
      ok "patched ${PM2_UNIT} with LimitNOFILE=65535 and restarted it"
    else
      ok "${PM2_UNIT} already has LimitNOFILE=65535"
    fi
  else
    warn "no pm2-*.service found — if pm2 isn't run under systemd, raise its"
    warn "shell's ulimit -n before 'pm2 resurrect', or run 'pm2 startup' first"
  fi
else
  warn "no passwordless sudo — ask an admin to raise nofile to 65535 for the app user"
fi

# ── 5. Process manager → gunicorn with workers ─────────────────────────────
log "API process (gunicorn workers)"
if ! command -v pm2 >/dev/null; then
  warn "pm2 not found — start manually: $VENV/bin/gunicorn -c gunicorn.conf.py app.main:app"
elif pm2 describe questx-backend 2>/dev/null | grep -q "gunicorn"; then
  pm2 reload questx-backend --update-env >/dev/null && ok "reloaded (already on gunicorn)"
else
  warn "switching from single worker to gunicorn (3 workers)…"
  pm2 delete questx-backend >/dev/null 2>&1 || true
  pm2 start "$APP_DIR/deploy/ecosystem.config.js" >/dev/null
  pm2 save >/dev/null
  ok "gunicorn started"
fi

# ── 6. nginx upload size (detect + advise; no risky auto-edit) ─────────────
# MUST be >= the API's MAX_UPLOAD_SIZE_MB (default 25m). A too-small value makes
# nginx reject image uploads with its own 413 before the app runs — and that
# response has no CORS header, so the browser shows an opaque "Failed to fetch".
log "nginx"
if have_sudo; then
  SITE="$(sudo grep -rl 'proxy_pass .*127.0.0.1:8000' /etc/nginx/sites-enabled/ 2>/dev/null | head -1 || true)"
  if [ -n "${SITE}" ]; then
    if sudo grep -q "client_max_body_size" "$SITE"; then
      CUR="$(sudo grep -oE 'client_max_body_size[[:space:]]+[0-9]+[a-zA-Z]*' "$SITE" | head -1 || true)"
      ok "client_max_body_size set in $(basename "$SITE")  ($CUR)  — ensure it is >= 30m"
    else
      warn "add  client_max_body_size 30m;  to the server{} block in $SITE  (for image uploads)"
    fi
  else
    warn "couldn't find the API's nginx site — ensure client_max_body_size >= 30m"
  fi
else
  warn "ensure your nginx server block has  client_max_body_size 30m;  (for image uploads)"
fi

# ── 7. Verify ──────────────────────────────────────────────────────────────
log "Verify"
sleep 3
if curl -sf http://127.0.0.1:8000/health >/tmp/questx_health 2>/dev/null; then
  ok "health: $(cat /tmp/questx_health)"
else
  warn "health check failed — check: pm2 logs questx-backend --lines 40"
fi
echo
