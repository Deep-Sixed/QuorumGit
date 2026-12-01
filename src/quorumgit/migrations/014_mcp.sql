-- The MCP server (docs/design/mcp-server.md, milestone 5a).
--
-- mcp_tokens: one bearer token per QuorumGit agent. Only the token's SHA-256
-- is stored; the token itself is shown once, when issued. A token resolves to
-- exactly one registered agent, and every MCP call is authorized as that
-- agent, with that agent's current role. A token is never a CLI identity and
-- grants nothing a tool does not: no tool issues tokens, changes roles,
-- authorizes room creators, or touches approvals.
--
-- Revocation is final: a revoked token stays revoked, and token rows are
-- never deleted, so the audit trail can always name the agent behind a call.
--
-- rooms.paused_at / paused_by_agent_id: an operator can pause a room. While
-- paused, no new turn starts (the dispatcher does not claim, and no reply is
-- accepted); a turn already running finishes.

-- quorumgit-statement
CREATE TABLE mcp_tokens (
    id INTEGER PRIMARY KEY,
    agent_id INTEGER NOT NULL REFERENCES agents(id),
    token_sha256 TEXT NOT NULL UNIQUE
        CHECK (length(token_sha256) = 64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    label TEXT NOT NULL DEFAULT '',
    created_by_agent_id INTEGER REFERENCES agents(id),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    revoked_at INTEGER,
    revoked_by_agent_id INTEGER REFERENCES agents(id)
);

-- quorumgit-statement
CREATE INDEX mcp_tokens_agent ON mcp_tokens(agent_id);

-- quorumgit-statement
CREATE TRIGGER mcp_tokens_revoke_only
BEFORE UPDATE ON mcp_tokens
WHEN OLD.revoked_at IS NOT NULL
  OR NEW.revoked_at IS NULL
  OR NEW.id IS NOT OLD.id
  OR NEW.agent_id IS NOT OLD.agent_id
  OR NEW.token_sha256 IS NOT OLD.token_sha256
  OR NEW.label IS NOT OLD.label
  OR NEW.created_by_agent_id IS NOT OLD.created_by_agent_id
  OR NEW.created_at IS NOT OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'MCP tokens can only be revoked, once');
END;

-- quorumgit-statement
CREATE TRIGGER mcp_tokens_no_delete
BEFORE DELETE ON mcp_tokens
BEGIN
    SELECT RAISE(ABORT, 'MCP tokens are never deleted');
END;

-- quorumgit-statement
ALTER TABLE rooms ADD COLUMN paused_at INTEGER;

-- quorumgit-statement
ALTER TABLE rooms ADD COLUMN paused_by_agent_id INTEGER REFERENCES agents(id);
