#!/bin/sh
set -e

echo "==> Running database migrations..."
python manage.py migrate --noinput

echo "==> Starting Gunicorn on port ${PORT:-8012}..."
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8012}" \
    --worker-class gthread \
    --workers 2 \
    --threads 4 \
    --keep-alive 2 \
    --timeout 20 \
    --access-logfile - \
    --error-logfile -
