-- Least-privilege database role for the Product Radar worker (the only container with internet egress).
-- Run as the database owner AFTER the latest Radar migration (20261104_0021), passing the password through the environment
-- (never on the command line):
--   docker exec -i -e PRM_RADAR_DB_PASSWORD <db-container> psql -U prm -d prm_docker -v ON_ERROR_STOP=1 < docker/radar-db-role.sql
-- Idempotent: re-running only resets the password and re-applies the grants.
\getenv radar_password PRM_RADAR_DB_PASSWORD
SELECT :'radar_password' ~ '^[A-Za-z0-9]{32,}$' AS password_ok \gset
\if :password_ok
\else
  -- ON_ERROR_STOP turns this into a non-zero exit before anything is created or changed.
  DO $$ BEGIN RAISE EXCEPTION 'PRM_RADAR_DB_PASSWORD ausente ou fraca (exigido: 32+ caracteres alfanumericos).'; END $$;
\endif

SELECT 'CREATE ROLE prm_radar LOGIN' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'prm_radar') \gexec
ALTER ROLE prm_radar WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT
  CONNECTION LIMIT 5 PASSWORD :'radar_password';
ALTER ROLE prm_radar SET statement_timeout = '60s';
ALTER ROLE prm_radar SET idle_in_transaction_session_timeout = '120s';

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM prm_radar;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM prm_radar;
GRANT CONNECT ON DATABASE prm_docker TO prm_radar;
GRANT USAGE ON SCHEMA public TO prm_radar;

-- Official catalog: read-only (comparison only; products and suppliers are never touched).
GRANT SELECT ON refined_catalog_runs, refined_catalog_items TO prm_radar;
-- Radar queue and discoveries: exactly what scripts/product_radar_worker.py and radar_service.execute_search need.
GRANT SELECT ON radar_sources, radar_searches, radar_products, radar_evidence, radar_matches,
  radar_opportunities, radar_history TO prm_radar;
GRANT INSERT ON radar_products, radar_evidence, radar_matches TO prm_radar;
-- Radar 2.0 (20261104_0021): sites descobertos automaticamente e perfil de mercado derivado do catálogo.
GRANT INSERT ON radar_sources TO prm_radar;
GRANT SELECT, INSERT, UPDATE ON radar_market_profiles TO prm_radar;
GRANT UPDATE ON radar_sources, radar_searches, radar_products, radar_evidence, radar_matches,
  radar_opportunities, radar_history TO prm_radar;
GRANT DELETE ON radar_products, radar_evidence, radar_matches, radar_opportunities TO prm_radar;
