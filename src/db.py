import logging
import sqlite3

from src.config import DB_PATH

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Inline migration SQL blocks
# ---------------------------------------------------------------------------

_MIGRATIONS = {
    1: """
CREATE TABLE IF NOT EXISTS jobs (
  job_uid          TEXT PRIMARY KEY,
  source_repo      TEXT NOT NULL,
  source_ref       TEXT,
  source_url       TEXT,
  apply_url        TEXT NOT NULL,
  company          TEXT NOT NULL,
  role_title       TEXT NOT NULL,
  location         TEXT,
  raw_payload_json TEXT,
  normalized_json  TEXT,
  status           TEXT NOT NULL DEFAULT 'NEW',
  fit_score        REAL,
  retry_count      INTEGER NOT NULL DEFAULT 0,
  next_attempt_at  TEXT,
  updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
  created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS queue (
  queue_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  job_uid    TEXT NOT NULL REFERENCES jobs(job_uid),
  status     TEXT NOT NULL DEFAULT 'QUEUED',
  locked_at  TEXT,
  locked_by  TEXT,
  attempts   INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_job_uid_active
  ON queue(job_uid) WHERE status IN ('QUEUED','LOCKED','RETRY');
CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
CREATE INDEX IF NOT EXISTS idx_queue_locked_at ON queue(locked_at);
""",

    2: """
CREATE TABLE IF NOT EXISTS applications (
  application_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  job_uid                 TEXT NOT NULL UNIQUE REFERENCES jobs(job_uid),
  route_used              TEXT,
  platform                TEXT,
  submitted_at            TEXT,
  status                  TEXT,
  confirmation_text       TEXT,
  receipt_screenshot_path TEXT
);
""",

    3: """
CREATE TABLE IF NOT EXISTS resume_versions (
  job_uid         TEXT PRIMARY KEY REFERENCES jobs(job_uid),
  output_tex_path TEXT,
  output_pdf_path TEXT,
  sha256          TEXT,
  model_meta_json TEXT,
  created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
""",

    4: """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
INSERT OR IGNORE INTO settings VALUES
  ('paused','false'),
  ('daily_cap','10'),
  ('fit_threshold','70'),
  ('lock_timeout_minutes','5'),
  ('worker_interval_seconds','120'),
  ('watcher_interval_seconds','900');
""",

    5: """
CREATE TABLE IF NOT EXISTS daily_counters (
  date  TEXT PRIMARY KEY,
  count INTEGER NOT NULL DEFAULT 0
);
""",

    6: """
CREATE TABLE IF NOT EXISTS notifications (
  notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type      TEXT NOT NULL,
  payload_json    TEXT,
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  sent_at         TEXT,
  status          TEXT NOT NULL DEFAULT 'PENDING'
);
CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status);
""",
}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def run_migrations(conn: sqlite3.Connection) -> None:
    applied = {
        row["version"]
        for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    }

    for version, sql in sorted(_MIGRATIONS.items()):
        if version in applied:
            logger.debug("Migration %d already applied, skipping.", version)
            continue
        logger.info("Applying migration %d.", version)
        try:
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations(version) VALUES (?)", (version,)
            )
            conn.commit()
        except sqlite3.Error as exc:
            logger.error("Migration %d failed: %s", version, exc)
            raise
        logger.info("Migration %d applied.", version)


def get_setting(conn: sqlite3.Connection, key: str, default: str = None) -> str:
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
