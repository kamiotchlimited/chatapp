#!/bin/sh
# Run database migrations
echo "Running database migrations..."
python manage.py migrate --noinput

# Start Daphne server
echo "Starting Daphne server..."
exec daphne -b 0.0.0.0 -p ${PORT:-8080} config.asgi:application
