-- Run once after the schema exists (the app creates tables on first start).
-- Makes the audit log append-only for the application role (plan §9).
-- Create a separate, non-owner role for the app so these grants bite:
--   CREATE ROLE agent_app LOGIN PASSWORD '...';
--   GRANT CONNECT ON DATABASE clipagent TO agent_app;
--   GRANT USAGE ON SCHEMA public TO agent_app;
--   GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO agent_app;
--   GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO agent_app;
--   REVOKE UPDATE, DELETE, TRUNCATE ON events FROM agent_app;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
