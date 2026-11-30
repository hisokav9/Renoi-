-- Rôles et base MikroZone (exécuté une fois, par un superutilisateur).
--   psql -v db=mikrozone -v migrator_password=… -v app_password=… -v system_password=… -f roles.sql
-- mz_migrator : propriétaire des objets, exécute Alembic (contourne la RLS).
-- mz_app      : API, bot, workers ; soumis à la RLS. L'API refuse de démarrer sinon.
-- mz_system   : relais de l'outbox et planification ; contourne la RLS, usage restreint.
CREATE ROLE mz_migrator LOGIN BYPASSRLS PASSWORD :'migrator_password';
CREATE ROLE mz_app LOGIN NOBYPASSRLS PASSWORD :'app_password';
CREATE ROLE mz_system LOGIN BYPASSRLS PASSWORD :'system_password';
CREATE DATABASE :"db" OWNER mz_migrator;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO mz_app, mz_system;
