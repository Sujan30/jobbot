import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import WORKER_ID
from src.db import get_connection, get_setting, run_migrations
from src.notify import (
    APPLICATION_FAILED,
    APPLICATION_SKIPPED,
    APPLICATION_SUBMITTED,
    WORKER_ERROR,
    emit,
)
from src.queue import claim_next_job, cleanup_stale_locks, release_job
from src.resume_engine import evaluate_fit, generate, load_base_resume
from src.router import route

logger = logging.getLogger(__name__)


def get_daily_count(conn: sqlite3.Connection) -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    row = conn.execute(
        "SELECT count FROM daily_counters WHERE date=?", (today,)
    ).fetchone()
    return row["count"] if row else 0


def increment_daily_count(conn: sqlite3.Connection) -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    with conn:
        conn.execute(
            """
            INSERT INTO daily_counters(date, count) VALUES(?, 1)
            ON CONFLICT(date) DO UPDATE SET count=count+1
            """,
            (today,),
        )


def process_one(conn: sqlite3.Connection) -> bool:
    """Execute one job from the queue. Returns True if a job was attempted."""

    # Step 1: Paused?
    if get_setting(conn, "paused", "false").lower() == "true":
        logger.info("Worker paused; skipping.")
        return False

    # Step 2: Daily cap?
    daily_cap = int(get_setting(conn, "daily_cap", "10"))
    if get_daily_count(conn) >= daily_cap:
        logger.info("Daily cap %d reached; skipping.", daily_cap)
        return False

    # Step 3: Claim next job
    cleanup_stale_locks(conn)
    claim = claim_next_job(conn, WORKER_ID)
    if claim is None:
        logger.info("Queue empty.")
        return False

    queue_id = claim["queue_id"]
    job_uid  = claim["job_uid"]
    logger.info("Claimed job %s (queue_id=%d)", job_uid, queue_id)

    # Step 4: Load job row
    row = conn.execute("SELECT * FROM jobs WHERE job_uid=?", (job_uid,)).fetchone()
    job = dict(row)
    job["job_uid"] = job_uid

    with conn:
        conn.execute(
            "UPDATE jobs SET normalized_json=? WHERE job_uid=?",
            (json.dumps({k: job[k] for k in ("company", "role_title", "location", "apply_url")}), job_uid),
        )

    # Step 5: Evaluate fit score
    fit_score = 0.0
    fit_reason = ""
    try:
        base_text = load_base_resume()
        fit_score, fit_reason = evaluate_fit(base_text, job)
        with conn:
            conn.execute("UPDATE jobs SET fit_score=? WHERE job_uid=?", (fit_score, job_uid))
        logger.info("Fit score for %s: %.1f (%s)", job_uid, fit_score, fit_reason)
    except Exception as exc:
        logger.error("Fit evaluation failed for %s: %s", job_uid, exc)

    # Step 6: Skip if below threshold
    fit_threshold = float(get_setting(conn, "fit_threshold", "70"))
    if fit_score < fit_threshold:
        logger.info("Skipping %s: score %.1f < threshold %.1f", job_uid, fit_score, fit_threshold)
        release_job(conn, queue_id, "SKIPPED", job_uid=job_uid, job_status="SKIPPED")
        emit(conn, APPLICATION_SKIPPED, {
            "job_uid":    job_uid,
            "company":    job["company"],
            "role_title": job["role_title"],
            "fit_score":  fit_score,
            "reason":     fit_reason,
        })
        return True

    # Step 7: Generate tailored resume
    try:
        pdf_path = generate(conn, job_uid, job)
        logger.info("Resume generated: %s", pdf_path)
    except Exception as exc:
        logger.error("Resume generation failed for %s: %s", job_uid, exc)
        _handle_failure(conn, queue_id, job_uid, job, f"Resume generation failed: {exc}")
        return True

    # Step 8-9: Route application
    try:
        result = route(conn, job, Path(pdf_path))
        route_used = result.pop("route_used")
        logger.info("Applied via %s for %s", route_used, job_uid)
    except Exception as exc:
        logger.error("Routing failed for %s: %s", job_uid, exc)
        _handle_failure(conn, queue_id, job_uid, job, f"Routing failed: {exc}")
        return True

    # Step 10: Record application (UNIQUE on job_uid prevents double-apply)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO applications(
                    job_uid, route_used, platform, submitted_at, status,
                    confirmation_text, receipt_screenshot_path
                ) VALUES (?, ?, ?, datetime('now'), 'SUBMITTED', ?, ?)
                """,
                (
                    job_uid, route_used,
                    result.get("platform", ""),
                    result.get("confirmation_text", ""),
                    result.get("receipt_screenshot_path"),
                ),
            )
    except sqlite3.IntegrityError:
        logger.warning("Duplicate application blocked for %s.", job_uid)
        release_job(conn, queue_id, "DONE", job_uid=job_uid, job_status="APPLIED")
        return True

    # Step 11: Increment daily counter
    increment_daily_count(conn)

    # Step 12: Notify and mark done
    emit(conn, APPLICATION_SUBMITTED, {
        "job_uid":           job_uid,
        "company":           job["company"],
        "role_title":        job["role_title"],
        "route_used":        route_used,
        "platform":          result.get("platform", ""),
        "confirmation_text": result.get("confirmation_text", ""),
    })
    release_job(conn, queue_id, "DONE", job_uid=job_uid, job_status="APPLIED")
    logger.info("Job %s processed successfully.", job_uid)
    return True


def _handle_failure(
    conn: sqlite3.Connection,
    queue_id: int,
    job_uid: str,
    job: dict,
    error_message: str,
) -> None:
    row = conn.execute(
        "SELECT retry_count FROM jobs WHERE job_uid=?", (job_uid,)
    ).fetchone()
    retry_count = (row["retry_count"] if row else 0) + 1
    with conn:
        conn.execute(
            "UPDATE jobs SET retry_count=? WHERE job_uid=?", (retry_count, job_uid)
        )

    if retry_count >= 3:
        release_job(conn, queue_id, "DONE", job_uid=job_uid, job_status="FAILED")
        logger.error("Job %s permanently failed after %d retries.", job_uid, retry_count)
    else:
        backoff_min = 5 * (2 ** retry_count)
        next_attempt = (datetime.now(timezone.utc) + timedelta(minutes=backoff_min)).isoformat()
        release_job(conn, queue_id, "RETRY", job_uid=job_uid,
                    job_status="NEW", next_attempt_at=next_attempt)
        logger.warning("Job %s will retry in %d min.", job_uid, backoff_min)

    emit(conn, WORKER_ERROR, {
        "job_uid":     job_uid,
        "company":     job.get("company", ""),
        "role_title":  job.get("role_title", ""),
        "error":       error_message,
        "retry_count": retry_count,
    })


def run_loop() -> None:
    """Infinite worker loop. Entry point for OpenClaw subprocess."""
    logging.basicConfig(level=logging.INFO)
    logger.info("Worker starting (id=%s).", WORKER_ID)

    while True:
        conn = None
        interval = 120
        try:
            conn = get_connection()
            run_migrations(conn)
            interval = int(get_setting(conn, "worker_interval_seconds", "120"))
            process_one(conn)
        except Exception as exc:
            logger.error("Unhandled worker error: %s", exc, exc_info=True)
            interval = 60
        finally:
            if conn:
                conn.close()
        time.sleep(interval)


if __name__ == "__main__":
    run_loop()
