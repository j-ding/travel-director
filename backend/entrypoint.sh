#!/bin/sh
set -e
# Apply database migrations, then start the API (one worker: the scheduler lives in-process).
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port 8787 --workers 1 --proxy-headers --no-server-header
