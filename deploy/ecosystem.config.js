// PM2 process definition for the QuestX API.
//
//   pm2 start deploy/ecosystem.config.js
//   pm2 save
//
// Runs gunicorn with 3 async workers (see gunicorn.conf.py). Override the
// worker count with WEB_CONCURRENCY in the environment.

module.exports = {
  apps: [
    {
      name: "questx-backend",
      cwd: "/var/www/questxbackend/quiz-system-backend",
      script: "venv/bin/gunicorn",
      args: "-c gunicorn.conf.py app.main:app",
      interpreter: "none",
      env: {
        WEB_CONCURRENCY: "3",
        BIND: "127.0.0.1:8000",
        LOG_LEVEL: "info",
      },
      max_memory_restart: "900M",
      autorestart: true,
      kill_timeout: 10000,
    },
  ],
};
