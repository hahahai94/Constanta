-- Go-owned additive migration: direct sender timeline scans used by REST
-- history/sync endpoints. Safe on top of an adopted Django schema and keeps
-- all existing rows intact.

CREATE INDEX IF NOT EXISTS idx_go_messages_sender_created ON messages (sender_id, created_at);
