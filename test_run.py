"""
JobBot end-to-end test runner.

Walks through every pipeline stage without submitting any real applications.
Run with the project venv:

    .venv/bin/python3 test_run.py
"""

import logging
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s  %(name)s  %(message)s",
)
log = logging.getLogger("test_run")


def section(title: str) -> None:
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


# ---------------------------------------------------------------------------
# STEP 1 — DB init
# ---------------------------------------------------------------------------
section("STEP 1 — DB init + migrations")

from src.db import get_connection, run_migrations, get_setting, set_setting

conn = get_connection()
run_migrations(conn)

tables = [r[0] for r in conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
).fetchall()]
print("Tables:", tables)

settings = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
print("Settings:", settings)


# ---------------------------------------------------------------------------
# STEP 2 — Watcher: fetch + parse + ingest
# ---------------------------------------------------------------------------
section("STEP 2 — Watcher: fetch jobs from GitHub")

from src.watcher import fetch_readme, parse_jobs, ingest_jobs

try:
    markdown = fetch_readme()
    print(f"Fetched {len(markdown):,} chars of README markdown")
except Exception as e:
    print(f"ERROR fetching README: {e}")
    print("Check GITHUB_TOKEN / GITHUB_REPO in .env, or your network connection.")
    sys.exit(1)

jobs_parsed = parse_jobs(markdown)
print(f"Parsed {len(jobs_parsed)} open job listings")
for j in jobs_parsed[:5]:
    print(f"  {j['company']:<30} {j['role_title']:<40} {j['location']}")
if len(jobs_parsed) > 5:
    print(f"  ... and {len(jobs_parsed) - 5} more")

new_count = ingest_jobs(conn, jobs_parsed)
print(f"Ingested {new_count} new jobs into DB (0 = all already known)")

total = conn.execute("SELECT count(*) FROM jobs").fetchone()[0]
queued = conn.execute("SELECT count(*) FROM queue WHERE status='QUEUED'").fetchone()[0]
print(f"DB now has {total} jobs total, {queued} queued")


# ---------------------------------------------------------------------------
# STEP 3 — Base resume extraction
# ---------------------------------------------------------------------------
section("STEP 3 — Base resume extraction")

from src.config import BASE_RESUME_PATH
from src.resume_engine import load_base_resume

if not Path(BASE_RESUME_PATH).exists():
    print(f"WARNING: BASE_RESUME_PATH not found: {BASE_RESUME_PATH}")
    print("Skipping resume extraction. Set BASE_RESUME_PATH in .env.")
    base_text = None
else:
    base_text = load_base_resume()
    print(f"Extracted {len(base_text):,} chars from {BASE_RESUME_PATH}")
    print("Preview:", base_text[:200].replace("\n", " "))


# ---------------------------------------------------------------------------
# STEP 4 — Fit scoring (stub or real OpenAI)
# ---------------------------------------------------------------------------
section("STEP 4 — Fit scoring")

from src.config import OPENAI_API_KEY
from src.resume_engine import evaluate_fit

if not jobs_parsed:
    print("No jobs to score — skipping.")
else:
    sample_job = jobs_parsed[0]
    if base_text is None:
        base_text = "Software engineer with experience in Python, ML, and distributed systems."
        print("Using placeholder resume text (no base resume found).")

    score, reason = evaluate_fit(base_text, sample_job)
    mode = "OpenAI" if OPENAI_API_KEY else "STUB"
    print(f"[{mode}] {sample_job['company']} — {sample_job['role_title']}")
    print(f"  Score : {score}")
    print(f"  Reason: {reason}")


# ---------------------------------------------------------------------------
# STEP 5 — Resume tailoring + LaTeX render (no PDF compile)
# ---------------------------------------------------------------------------
section("STEP 5 — LLM tailor + LaTeX render")

from src.resume_engine import tailor_resume, render_latex
import shutil

if not jobs_parsed:
    print("No jobs — skipping.")
else:
    tailored_body, meta = tailor_resume(base_text, sample_job)
    mode = meta.get("model", "stub")
    print(f"[{mode}] Tailored body ({len(tailored_body)} chars):")
    print(tailored_body[:300])

    tex_source = render_latex(tailored_body)
    print(f"\nRendered LaTeX ({len(tex_source)} chars):")
    print(tex_source[:400])


# ---------------------------------------------------------------------------
# STEP 6 — PDF compile (requires pdflatex)
# ---------------------------------------------------------------------------
section("STEP 6 — PDF compile")

if not shutil.which("pdflatex"):
    print("pdflatex not found — skipping PDF compilation.")
    print("Install with:  brew install --cask mactex")
    print("Then open a new shell so pdflatex is on PATH.")
else:
    from src.resume_engine import generate

    test_job_uid = "testrun00"
    test_job = {
        "company":    sample_job["company"],
        "role_title": sample_job["role_title"],
        "location":   sample_job["location"],
        "apply_url":  sample_job["apply_url"],
    }

    try:
        pdf_path = generate(conn, test_job_uid, test_job)
        print(f"PDF generated: {pdf_path}")
        print(f"Open it with:  open \"{pdf_path}\"")
    except Exception as e:
        print(f"PDF generation failed: {e}")


# ---------------------------------------------------------------------------
# STEP 7 — Queue state + platform detection
# ---------------------------------------------------------------------------
section("STEP 7 — Queue state + platform detection")

from src.router import detect_platform

rows = conn.execute(
    "SELECT j.company, j.role_title, j.apply_url, q.status "
    "FROM queue q JOIN jobs j ON j.job_uid=q.job_uid "
    "LIMIT 10"
).fetchall()

print(f"{'Company':<30} {'Role':<35} {'Platform':<15} {'Queue'}")
print("-" * 90)
for r in rows:
    platform = detect_platform(r["apply_url"])
    print(f"{r['company']:<30} {r['role_title']:<35} {platform:<15} {r['status']}")


# ---------------------------------------------------------------------------
# STEP 8 — Notifications table
# ---------------------------------------------------------------------------
section("STEP 8 — Notifications")

notes = conn.execute(
    "SELECT event_type, payload_json, created_at FROM notifications ORDER BY notification_id DESC LIMIT 5"
).fetchall()
if notes:
    for n in notes:
        print(f"[{n['created_at']}] {n['event_type']}: {n['payload_json'][:80]}")
else:
    print("No notifications yet.")


# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
section("DONE")
print("All pipeline stages completed without submitting any applications.")
print()
print("To process a real job from the queue (will attempt actual submission):")
print("  .venv/bin/python3 -m src.worker")
print()
print("Or to dry-run a single job:")
print("  .venv/bin/python3 -c \"")
print("  import logging; logging.basicConfig(level=logging.INFO)")
print("  from src.db import get_connection, run_migrations")
print("  from src.worker import process_one")
print("  conn = get_connection(); run_migrations(conn)")
print("  print(process_one(conn))")
print("  \"")