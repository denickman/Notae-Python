-- Runs once, the first time the postgres container starts with an empty data volume.
-- POSTGRES_DB (notae) is already created by the official image from env vars;
-- we only need to add the second database used by the test suite.

CREATE DATABASE notae_test;
GRANT ALL PRIVILEGES ON DATABASE notae_test TO notae;
