import hashlib
import json
import logging
import re
import sqlite3

import requests

from src.config import GITHUB_REPO, GITHUB_BRANCH, GITHUB_TOKEN
from src.notify import JOB_DISCOVERED, emit

logger = logging.getLogger(__name__)

_GITHUB_API_BASE = "https://api.github.com"


def fetch_readme(token: str = GITHUB_TOKEN) -> str:
    """Fetch raw README.md markdown from GitHub API."""
    url = f"{_GITHUB_API_BASE}/repos/{GITHUB_REPO}/contents/README.md"
    params = {"ref": GITHUB_BRANCH}
    headers = {"Accept": "application/vnd.github.raw+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(url, headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    return resp.text


def _clean_cell(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^\)]*\)", r"\1", text)
    text = re.sub(r"\*+([^*]+)\*+", r"\1", text)
    text = re.sub(r"[\U0001F1E0-\U0001F1FF\U0001F300-\U0001FAFF]", "", text)
    return text.strip()


def parse_jobs(markdown: str) -> list[dict]:
    """Parse GitHub-flavored markdown table into job dicts. Skip locked rows."""
    jobs = []
    lines = markdown.splitlines()

    header_idx = None
    header_cols = []
    for i, line in enumerate(lines):
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        lower = [c.lower() for c in cells]
        if any("company" in c for c in lower) and (
            any("role" in c for c in lower) or any("position" in c for c in lower)
        ):
            header_idx = i
            header_cols = lower
            break

    if header_idx is None:
        logger.warning("No job table header found in README.")
        return []

    def find_col(*keywords):
        for kw in keywords:
            for idx, col in enumerate(header_cols):
                if kw in col:
                    return idx
        return -1

    col_company  = find_col("company")
    col_role     = find_col("role", "position", "title")
    col_location = find_col("location")
    col_link     = find_col("application", "apply", "link", "url")

    if col_company == -1 or col_role == -1 or col_link == -1:
        logger.error("Could not identify required columns: %s", header_cols)
        return []

    link_re = re.compile(r"\[([^\]]*)\]\((https?://[^\)]+)\)")
    href_re = re.compile(r'href=["\']?(https?://[^\s"\'<>]+)', re.IGNORECASE)

    for line in lines[header_idx + 2:]:
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) <= max(col_company, col_role, col_link):
            continue

        company   = _clean_cell(cells[col_company])
        role_raw  = cells[col_role]
        location  = _clean_cell(cells[col_location]) if col_location != -1 and col_location < len(cells) else ""
        link_cell = cells[col_link]

        # Skip closed/locked listings
        if "\U0001F512" in role_raw or "🔒" in role_raw:
            continue

        role = _clean_cell(role_raw)

        match = link_re.search(link_cell)
        href_match = href_re.search(link_cell)
        if match:
            apply_url = match.group(2)
        elif href_match:
            apply_url = href_match.group(1)
        elif link_cell.startswith("http"):
            apply_url = link_cell
        else:
            continue

        if not company or not role:
            continue

        jobs.append({
            "company":    company,
            "role_title": role,
            "location":   location,
            "apply_url":  apply_url,
        })

    return jobs


def make_job_uid(company: str, role: str, apply_url: str) -> str:
    def normalize(s):
        return re.sub(r"\s+", " ", s.lower().strip())
    payload = f"{normalize(company)}|{normalize(role)}|{normalize(apply_url)}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def ingest_jobs(conn: sqlite3.Connection, jobs: list[dict]) -> int:
    """Insert new jobs idempotently and enqueue them. Returns count of new rows."""
    new_count = 0
    source_url = f"https://github.com/{GITHUB_REPO}"

    for job in jobs:
        job_uid = make_job_uid(job["company"], job["role_title"], job["apply_url"])
        raw_payload = json.dumps(job)

        with conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs(
                    job_uid, source_repo, source_ref, source_url,
                    apply_url, company, role_title, location,
                    raw_payload_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW')
                """,
                (
                    job_uid, GITHUB_REPO, GITHUB_BRANCH, source_url,
                    job["apply_url"], job["company"], job["role_title"],
                    job["location"], raw_payload,
                ),
            )

        if cursor.rowcount == 1:
            with conn:
                conn.execute(
                    "INSERT INTO queue(job_uid) VALUES (?)", (job_uid,)
                )
            emit(conn, JOB_DISCOVERED, {
                "job_uid":    job_uid,
                "company":    job["company"],
                "role_title": job["role_title"],
                "apply_url":  job["apply_url"],
            })
            new_count += 1

    return new_count


def run_once(conn: sqlite3.Connection) -> int:
    """Full watcher cycle: fetch → parse → ingest. Returns count of new jobs."""
    try:
        markdown = fetch_readme()
    except Exception as exc:
        logger.error("Failed to fetch README: %s", exc)
        return 0

    jobs = parse_jobs(markdown)
    logger.info("Parsed %d job entries from README.", len(jobs))

    n = ingest_jobs(conn, jobs)
    logger.info("Discovered %d new jobs.", n)

    if n > 0:
        emit(conn, JOB_DISCOVERED, {"count": n})

    return n


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    from src.db import get_connection, run_migrations
    conn = get_connection()
    run_migrations(conn)
    count = run_once(conn)
    print(f"Discovered {count} new jobs.")
    sys.exit(0)
