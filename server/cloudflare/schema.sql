CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  poll_hash TEXT NOT NULL,
  state_hash TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  payload TEXT NOT NULL,
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
CREATE TABLE IF NOT EXISTS grants (
  id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  secret_hash TEXT NOT NULL,
  payload TEXT NOT NULL,
  expires INTEGER NOT NULL,
  refresh_lock INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS grants_expiry ON grants(expires);
CREATE TABLE IF NOT EXISTS limits (
  bucket TEXT PRIMARY KEY,
  count INTEGER NOT NULL,
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS limits_expiry ON limits(expires);
CREATE TABLE IF NOT EXISTS media (
  grant_id TEXT NOT NULL, id TEXT NOT NULL, size INTEGER NOT NULL,
  sha256 TEXT NOT NULL, status TEXT NOT NULL, read_hash TEXT NOT NULL UNIQUE,
  payload TEXT NOT NULL, expires INTEGER NOT NULL,
  PRIMARY KEY(grant_id,id)
);
CREATE INDEX IF NOT EXISTS media_expiry ON media(expires);
