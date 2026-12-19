#!/bin/sh
# Creates or updates ticketlab_migrator and ticketlab_app with scripts/bootstrap_db_roles.sql
# (S-11). Runs once on the first start of an empty data volume (postgres image initdb hook); safe
# to run again by hand for a password rotation.
# Passwords are read from the environment and turned into SCRAM-SHA-256 verifiers here, on the
# client: they never appear on a command line and the server never receives them in cleartext.
set -eu
SCRIPTS=/ticketlab-scripts
TICKETLAB_DB_NAME="${POSTGRES_DB:?}"
TICKETLAB_DB_APP_SCRAM="$(perl "$SCRIPTS/scram_verifier.pl" TICKETLAB_DB_APP_PASSWORD)"
TICKETLAB_DB_MIGRATOR_SCRAM="$(perl "$SCRIPTS/scram_verifier.pl" TICKETLAB_DB_MIGRATOR_PASSWORD)"
export TICKETLAB_DB_NAME TICKETLAB_DB_APP_SCRAM TICKETLAB_DB_MIGRATOR_SCRAM
psql --no-psqlrc --username "${POSTGRES_USER:?}" --dbname "$TICKETLAB_DB_NAME" \
  -f "$SCRIPTS/bootstrap_db_roles.sql"
