#!/bin/sh
# Entrypoint-only fresh PGDATA bootstrap. Never invoked by Resume or Upgrade.
set -eu
psql --no-psqlrc --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_role CRAFTCORE_APP_ROLE
\getenv app_password CRAFTCORE_APP_PASSWORD
\getenv app_database POSTGRES_DB
CREATE ROLE :"app_role" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_password';
ALTER DATABASE :"app_database" OWNER TO :"app_role";
ALTER SCHEMA public OWNER TO pg_database_owner;
SQL
