-- Esquema portátil (PostgreSQL em produção, SQLite nos testes). Tempos em segundos Unix (BIGINT); ids são texto gerado pelo app.
CREATE TABLE IF NOT EXISTS users (
  sub TEXT PRIMARY KEY,
  username TEXT,
  username_lc TEXT,
  display_name TEXT NOT NULL DEFAULT '',
  bio TEXT NOT NULL DEFAULT '',
  accent BIGINT NOT NULL DEFAULT 4286242047,
  privacy TEXT NOT NULL DEFAULT '{}',
  show_flags TEXT NOT NULL DEFAULT '{}',
  created_at BIGINT NOT NULL,
  last_seen BIGINT NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS users_username_lc_uq ON users (username_lc);
CREATE TABLE IF NOT EXISTS friendships (
  a TEXT NOT NULL,
  b TEXT NOT NULL,
  status TEXT NOT NULL,
  requester TEXT NOT NULL,
  created_at BIGINT NOT NULL,
  PRIMARY KEY (a, b)
);
CREATE TABLE IF NOT EXISTS blocks (
  blocker TEXT NOT NULL,
  blocked TEXT NOT NULL,
  created_at BIGINT NOT NULL,
  PRIMARY KEY (blocker, blocked)
);
CREATE TABLE IF NOT EXISTS reports (
  id TEXT PRIMARY KEY,
  reporter TEXT NOT NULL,
  target TEXT NOT NULL,
  reason TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
  id TEXT PRIMARY KEY,
  user_sub TEXT NOT NULL,
  type TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at BIGINT NOT NULL,
  read_at BIGINT
);
CREATE INDEX IF NOT EXISTS notifications_user_idx ON notifications (user_sub, created_at);
