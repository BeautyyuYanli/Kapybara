#!/usr/bin/env bash
# Initialize two strictly isolated logical databases and dedicated least-privilege roles
# (`kaly` and `kapy`) on the single shared PostgreSQL 17 instance (Design D10).
#
# Mounted into postgres:17-alpine at /docker-entrypoint-initdb.d/01-init-dbs.sh:ro.
# Neither role has SUPERUSER/CREATEDB/CREATEROLE, and PUBLIC CONNECT is revoked on
# both databases so Kaly and Kapy cannot cross-query each other's schemas.

set -euo pipefail

KALY_DB="${KALY_POSTGRES_DB:-kaly}"
KALY_USER="${KALY_POSTGRES_USER:-kaly}"
KALY_PASS="${KALY_POSTGRES_PASSWORD:?KALY_POSTGRES_PASSWORD is required}"

KAPY_DB="${KAPY_POSTGRES_DB:-kapy}"
KAPY_USER="${KAPY_POSTGRES_USER:-kapy}"
KAPY_PASS="${KAPY_POSTGRES_PASSWORD:?KAPY_POSTGRES_PASSWORD is required}"

psql -v ON_ERROR_STOP=1 \
    --username "${POSTGRES_USER}" \
    --dbname "${POSTGRES_DB}" \
    -v kaly_db="${KALY_DB}" \
    -v kaly_user="${KALY_USER}" \
    -v kaly_pass="${KALY_PASS}" \
    -v kapy_db="${KAPY_DB}" \
    -v kapy_user="${KAPY_USER}" \
    -v kapy_pass="${KAPY_PASS}" <<'EOSQL'
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'kaly_user', :'kaly_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'kaly_user') \gexec

SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L', :'kapy_user', :'kapy_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'kapy_user') \gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'kaly_db', :'kaly_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'kaly_db') \gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'kapy_db', :'kapy_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'kapy_db') \gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'kaly_db') \gexec
SELECT format('GRANT ALL ON DATABASE %I TO %I', :'kaly_db', :'kaly_user') \gexec

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'kapy_db') \gexec
SELECT format('GRANT ALL ON DATABASE %I TO %I', :'kapy_db', :'kapy_user') \gexec
EOSQL
