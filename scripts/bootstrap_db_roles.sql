-- Creates or updates the two TicketLab database roles (S-11 in docs/spec/11-security.md).
-- Run as the administrative user through infra/postgres/initdb/10-bootstrap-roles.sh: the postgres
-- container's POSTGRES_USER locally, the RDS master user in aws (08-aws.md).
-- Safe to re-run (also how passwords are rotated): roles are created only if missing.
-- Inputs, read from the environment with \getenv (never psql -v, so never on a command line):
--   TICKETLAB_DB_NAME, and TICKETLAB_DB_APP_SCRAM / TICKETLAB_DB_MIGRATOR_SCRAM: SCRAM-SHA-256
--   verifiers computed on the client by scripts/scram_verifier.pl. The server never receives a
--   cleartext password, so none can reach its logs (log_statement=ddl on RDS).
-- Table grants for ticketlab_app (SELECT/INSERT/UPDATE, DELETE only on event_staff and
-- ticket_types) are in the Alembic migration that creates each table.

\set ON_ERROR_STOP on
\getenv db_name TICKETLAB_DB_NAME
\getenv app_scram TICKETLAB_DB_APP_SCRAM
\getenv migrator_scram TICKETLAB_DB_MIGRATOR_SCRAM
\if :{?db_name}
\else
  \warn 'TICKETLAB_DB_NAME is not set'
  \quit 3
\endif
\if :{?app_scram}
\else
  \warn 'TICKETLAB_DB_APP_SCRAM is not set'
  \quit 3
\endif
\if :{?migrator_scram}
\else
  \warn 'TICKETLAB_DB_MIGRATOR_SCRAM is not set'
  \quit 3
\endif

BEGIN;

-- ticketlab_migrator: DDL, used only by Alembic.
SELECT 'CREATE ROLE ticketlab_migrator LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticketlab_migrator') \gexec
ALTER ROLE ticketlab_migrator WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'migrator_scram';

-- ticketlab_app: DML only, with the S-11 timeouts.
SELECT 'CREATE ROLE ticketlab_app LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ticketlab_app') \gexec
ALTER ROLE ticketlab_app WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_scram';
ALTER ROLE ticketlab_app SET statement_timeout = '5s';
ALTER ROLE ticketlab_app SET idle_in_transaction_session_timeout = '30s';

REVOKE ALL ON DATABASE :"db_name" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db_name" TO ticketlab_app;
-- CREATE on the database is required for ticketlab_migrator to own the public schema.
GRANT CONNECT, CREATE ON DATABASE :"db_name" TO ticketlab_migrator;

-- On RDS the master user is not a superuser: it must be a member of the new owner to hand over
-- the schema. Harmless for a local superuser and on a re-run.
GRANT ticketlab_migrator TO CURRENT_USER;

COMMIT;

\connect :"db_name"
BEGIN;
ALTER SCHEMA public OWNER TO ticketlab_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ticketlab_app;
COMMIT;
