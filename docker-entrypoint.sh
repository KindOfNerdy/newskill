#!/bin/sh
set -e

# Run the one-shot DB schema migrations to completion *before* any web/worker
# process starts. Keeps them out of the request-serving path so gunicorn is
# reachable immediately after boot instead of after every worker has finished
# importing app.py.
echo "[entrypoint] applying DB migrations..."
python -c "import app; app.run_migrations()"
echo "[entrypoint] migrations done, starting supervisord"

exec supervisord -c /app/supervisord.conf -n
