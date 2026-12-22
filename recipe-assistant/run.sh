#!/bin/bash
set -e

# Initialize Postgres data directory if needed
if [ ! -f "/data/postgres/PG_VERSION" ]; then
    mkdir -p /data/postgres
    chown postgres:postgres /data/postgres
    su postgres -c "/usr/lib/postgresql/16/bin/initdb -D /data/postgres"
fi

# Ensure postgres owns the data dir
chown -R postgres:postgres /data/postgres

# Start Postgres temporarily to run migrations. The memory limit is the one
# supervisord.conf sets for the server that stays (what for: see there).
su postgres -c "ulimit -v 1048576 2>/dev/null || echo 'Postgres: Speichergrenze nicht gesetzt, Start ohne Grenze.' >&2; /usr/lib/postgresql/16/bin/pg_ctl -D /data/postgres -l /tmp/pg_init.log start"

# Wait for Postgres to be ready
until su postgres -c "pg_isready -q"; do
    sleep 1
done

# Create database and user if they don't exist
su postgres -c "psql -tc \"SELECT 1 FROM pg_database WHERE datname = 'recipe'\" | grep -q 1 || psql -c \"CREATE DATABASE recipe\""
su postgres -c "psql -tc \"SELECT 1 FROM pg_roles WHERE rolname = 'recipe'\" | grep -q 1 || psql -c \"CREATE USER recipe WITH PASSWORD 'recipe'\""
su postgres -c "psql -c \"GRANT ALL PRIVILEGES ON DATABASE recipe TO recipe\""
su postgres -c "psql -d recipe -c \"GRANT ALL ON SCHEMA public TO recipe\""

# The assistant's read-only role (its SELECT rights on the v_* views follow
# after the migration). A failure here must never stop the start-up: without
# the role only the assistant's SQL tool stays off. The heredoc is quoted so
# that bash leaves the $$ alone.
if ! su postgres -c "psql -d recipe -v ON_ERROR_STOP=1" <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'assistant_ro') THEN
        CREATE ROLE assistant_ro LOGIN PASSWORD 'assistant_ro';
    END IF;
END
$$;
ALTER ROLE assistant_ro SET default_transaction_read_only = on;
ALTER ROLE assistant_ro SET statement_timeout = '5s';
ALTER ROLE assistant_ro SET temp_file_limit = '64MB';
ALTER ROLE assistant_ro SET jit = off;
GRANT CONNECT ON DATABASE recipe TO assistant_ro;
SQL
then
    echo "Assistent: Rolle assistant_ro nicht angelegt (psql fehlgeschlagen) – SQL-Werkzeug aus, Start geht weiter." >&2
fi

# Run Alembic migrations
cd /app/backend
alembic upgrade head

# SELECT on every view for the assistant's role, after each migration (a
# recreated view has lost its rights). No rights on any table. Like the role,
# never a reason to stop the start-up.
if ! su postgres -c "psql -d recipe -v ON_ERROR_STOP=1" <<'SQL'
DO $$
DECLARE
    v record;
BEGIN
    FOR v IN
        SELECT viewname FROM pg_views WHERE schemaname = 'public' AND viewname LIKE 'v\_%'
    LOOP
        EXECUTE format('GRANT SELECT ON public.%I TO assistant_ro', v.viewname);
    END LOOP;
END
$$;
SQL
then
    echo "Assistent: Leserechte auf die v_-Sichten nicht vergeben (psql fehlgeschlagen) – SQL-Werkzeug aus, Start geht weiter." >&2
fi

# Stop temporary Postgres (Supervisor will restart it)
su postgres -c "/usr/lib/postgresql/16/bin/pg_ctl -D /data/postgres stop"

# Start Supervisor (manages Postgres + uvicorn)
exec supervisord -c /app/supervisord.conf
