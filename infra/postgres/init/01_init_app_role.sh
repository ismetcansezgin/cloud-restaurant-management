#!/usr/bin/env bash
set -euo pipefail

# Day 02 PostgreSQL Initialization Script (NFR-4 Multi-Tenant RLS)
# Creates the non-superuser, NOBYPASSRLS application role (restaurant_app)
# used by all backend microservices so FORCE ROW LEVEL SECURITY is always enforced.

APP_USER="${POSTGRES_APP_USER:-restaurant_app}"
APP_PASSWORD="${POSTGRES_APP_PASSWORD:-change_me_local_dev_only}"

psql -v ON_ERROR_STOP=1 \
     --username "$POSTGRES_USER" \
     --dbname "$POSTGRES_DB" \
     --set=app_user="$APP_USER" \
     --set=app_password="$APP_PASSWORD" \
     --set=db_name="$POSTGRES_DB" <<-'EOSQL'
    CREATE EXTENSION IF NOT EXISTS pgcrypto;

    SELECT format(
        'CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT',
        :'app_user',
        :'app_password'
    )
    WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
    \gexec

    SELECT format('GRANT CONNECT ON DATABASE %I TO %I', :'db_name', :'app_user')
    \gexec

    SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'app_user')
    \gexec

    SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO %I', :'app_user')
    \gexec

    SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'app_user')
    \gexec

    -- Ensure future tables & sequences created by Alembic (admin user) grant DML to app role automatically
    SELECT format(
        'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
        :'app_user'
    )
    \gexec

    SELECT format(
        'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I',
        :'app_user'
    )
    \gexec
EOSQL

echo "[init-db] Role '${APP_USER}' ensured with NOSUPERUSER NOBYPASSRLS privileges on '${POSTGRES_DB}'."
