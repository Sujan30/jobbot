import logging
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from src.config import WORKER_ID
from src.db import get_setting

logger = logging.getLogger(__name__)


def claim_next_job(
    conn: sqlite3.Connection, worker_id: str = WORKER_ID
) -> Optional[dict]:
    """Atomically claim the next QUEUED or RETRY job using BEGIN IMMEDIATE."""
    now_iso = datetime.now(timezone.utc).isoformat()

    conn.execute("BEGIN IMMEDIATE")
    try:
        # Unlock stale locks inline before selecting
        timeout_minutes = int(get_setting(conn, "lock_timeout_minutes", "5"))
        conn.execute(
            """
            UPDATE queue
            SET status='QUEUED', locked_at=NULL, locked_by=NULL, updated_at=?
            WHERE status='LOCKED'
              AND locked_at <= datetime(?, '-' || ? || ' minutes')
            """,
            (now_iso, now_iso, str(timeout_minutes)),
        )

        row = conn.execute(
            """
            SELECT q.queue_id, q.job_uid, q.attempts
            FROM queue q
            JOIN jobs j ON j.job_uid = q.job_uid
            WHERE q.status IN ('QUEUED', 'RETRY')
              AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= ?)
            ORDER BY q.queue_id ASC
            LIMIT 1
            """,
            (now_iso,),
        ).fetchone()

        if row is None:
            conn.execute("ROLLBACK")
            return None

        queue_id = row["queue_id"]
        job_uid  = row["job_uid"]
        attempts = row["attempts"]

        conn.execute(
            """
            UPDATE queue
            SET status='LOCKED', locked_at=?, locked_by=?,
                attempts=attempts+1, updated_at=?
            WHERE queue_id=?
            """,
            (now_iso, worker_id, now_iso, queue_id),
        )
        conn.execute(
            """
            UPDATE jobs
            SET status='IN_PROGRESS', updated_at=?
            WHERE job_uid=?
            """,
            (now_iso, job_uid),
        )
        conn.execute("COMMIT")
        return {"queue_id": queue_id, "job_uid": job_uid, "attempts": attempts + 1}

    except sqlite3.Error:
        conn.execute("ROLLBACK")
        raise


def release_job(
    conn: sqlite3.Connection,
    queue_id: int,
    status: str,
    job_uid: str = None,
    job_status: str = None,
    next_attempt_at: str = None,
) -> None:
    """Update queue row to DONE/RETRY/SKIPPED and optionally update jobs row."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.execute(
            """
            UPDATE queue
            SET status=?, locked_at=NULL, locked_by=NULL, updated_at=?
            WHERE queue_id=?
            """,
            (status, now_iso, queue_id),
        )
        if job_uid and job_status:
            conn.execute(
                """
                UPDATE jobs
                SET status=?, next_attempt_at=?, updated_at=?
                WHERE job_uid=?
                """,
                (job_status, next_attempt_at, now_iso, job_uid),
            )


def cleanup_stale_locks(conn: sqlite3.Connection) -> int:
    """Reset stale LOCKED rows to QUEUED. Returns count released."""
    timeout_minutes = int(get_setting(conn, "lock_timeout_minutes", "5"))
    now_iso = datetime.now(timezone.utc).isoformat()
    with conn:
        result = conn.execute(
            """
            UPDATE queue
            SET status='QUEUED', locked_at=NULL, locked_by=NULL, updated_at=?
            WHERE status='LOCKED'
              AND locked_at <= datetime(?, '-' || ? || ' minutes')
            """,
            (now_iso, now_iso, str(timeout_minutes)),
        )
    if result.rowcount > 0:
        logger.warning("Released %d stale locks.", result.rowcount)
    return result.rowcount
