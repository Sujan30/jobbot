import json
import logging
import sqlite3
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

JOB_DISCOVERED        = "JOB_DISCOVERED"
APPLICATION_SUBMITTED = "APPLICATION_SUBMITTED"
APPLICATION_SKIPPED   = "APPLICATION_SKIPPED"
APPLICATION_FAILED    = "APPLICATION_FAILED"
WORKER_ERROR          = "WORKER_ERROR"

VALID_EVENT_TYPES = {
    JOB_DISCOVERED,
    APPLICATION_SUBMITTED,
    APPLICATION_SKIPPED,
    APPLICATION_FAILED,
    WORKER_ERROR,
}


def emit(conn: sqlite3.Connection, event_type: str, payload_dict: dict) -> int:
    if event_type not in VALID_EVENT_TYPES:
        raise ValueError(f"Unknown event type: {event_type!r}")

    payload_json = json.dumps(payload_dict, default=str)
    now_iso = datetime.now(timezone.utc).isoformat()

    with conn:
        cursor = conn.execute(
            """
            INSERT INTO notifications(event_type, payload_json, created_at, status)
            VALUES (?, ?, ?, 'PENDING')
            """,
            (event_type, payload_json, now_iso),
        )

    logger.debug("Emitted notification %d: %s", cursor.lastrowid, event_type)
    return cursor.lastrowid
