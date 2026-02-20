import logging
import smtplib
import sqlite3
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests

from src.config import EMAIL_FROM, RECEIPTS_DIR, SMTP_HOST, SMTP_PASSWORD, SMTP_PORT, SMTP_USER

logger = logging.getLogger(__name__)

PLATFORM_PATTERNS = {
    "greenhouse":      ["greenhouse.io", "boards.greenhouse"],
    "lever":           ["lever.co", "jobs.lever"],
    "workday":         ["myworkdayjobs.com", "workday.com"],
    "ashby":           ["ashbyhq.com", "jobs.ashby"],
    "smartrecruiters": ["smartrecruiters.com"],
}


def detect_platform(apply_url: str) -> str:
    if apply_url.startswith("mailto:"):
        return "email"
    netloc = urlparse(apply_url).netloc.lower()
    for platform, patterns in PLATFORM_PATTERNS.items():
        if any(p in netloc for p in patterns):
            return platform
    return "other"


def apply_via_api(job: dict, resume_path: Path) -> Optional[dict]:
    """Attempt API submission. Returns result dict or None (falls through to browser)."""
    platform = detect_platform(job["apply_url"])
    if platform == "greenhouse":
        return _apply_greenhouse(job, resume_path)
    if platform == "lever":
        return _apply_lever(job, resume_path)
    return None


def _apply_greenhouse(job: dict, resume_path: Path) -> Optional[dict]:
    parsed = urlparse(job["apply_url"])
    parts = parsed.path.strip("/").split("/")
    try:
        board_token = parts[0]
        job_id = parts[-1]
    except IndexError:
        logger.error("Cannot parse Greenhouse URL: %s", job["apply_url"])
        return None

    api_url = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs/{job_id}"
    with open(resume_path, "rb") as f:
        try:
            resp = requests.post(
                api_url,
                data={
                    "first_name": "Applicant",
                    "last_name":  "Bot",
                    "email":      SMTP_USER or "applicant@example.com",
                    "phone":      "555-000-0000",
                },
                files={"resume": (resume_path.name, f, "application/pdf")},
                timeout=30,
            )
            resp.raise_for_status()
            return {"platform": "greenhouse", "confirmation_text": resp.text[:500]}
        except requests.RequestException as exc:
            logger.warning("Greenhouse API failed: %s", exc)
            return None


def _apply_lever(job: dict, resume_path: Path) -> Optional[dict]:
    apply_url = job["apply_url"].rstrip("/") + "/apply"
    with open(resume_path, "rb") as f:
        try:
            resp = requests.post(
                apply_url,
                data={
                    "name":  "Applicant Bot",
                    "email": SMTP_USER or "applicant@example.com",
                    "phone": "555-000-0000",
                },
                files={"resume": (resume_path.name, f, "application/pdf")},
                timeout=30,
            )
            resp.raise_for_status()
            return {"platform": "lever", "confirmation_text": resp.text[:500]}
        except requests.RequestException as exc:
            logger.warning("Lever API failed: %s", exc)
            return None


def apply_via_browser(job: dict, resume_path: Path) -> Optional[dict]:
    """Headless Chromium form fill. Returns result dict or None on failure."""
    try:
        from playwright.sync_api import TimeoutError as PWTimeout
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error("playwright not installed. Run: pip install playwright && playwright install chromium")
        return None

    job_uid = job.get("job_uid", "unknown")
    screenshot_path = RECEIPTS_DIR / f"{job_uid}.png"
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(job["apply_url"], timeout=30000, wait_until="networkidle")

            for sel in ['input[name="name"]', 'input[id*="name"]', 'input[placeholder*="Name"]']:
                if page.locator(sel).count() > 0:
                    page.fill(sel, "Applicant Bot")
                    break

            for sel in ['input[type="email"]', 'input[name="email"]']:
                if page.locator(sel).count() > 0:
                    page.fill(sel, SMTP_USER or "applicant@example.com")
                    break

            for sel in ['input[type="file"]']:
                if page.locator(sel).count() > 0:
                    page.set_input_files(sel, str(resume_path))
                    break

            for sel in [
                'button[type="submit"]', 'input[type="submit"]',
                'button:has-text("Submit")', 'button:has-text("Apply")',
            ]:
                if page.locator(sel).count() > 0:
                    page.click(sel)
                    break

            page.wait_for_timeout(3000)
            page.screenshot(path=str(screenshot_path), full_page=True)

            return {
                "platform":                "browser",
                "confirmation_text":       page.title(),
                "receipt_screenshot_path": str(screenshot_path),
            }
        except PWTimeout:
            logger.warning("Browser apply timed out for %s", job["apply_url"])
            return None
        except Exception as exc:
            logger.error("Browser apply error: %s", exc)
            return None
        finally:
            browser.close()


def apply_via_email(job: dict, resume_path: Path) -> Optional[dict]:
    """Send application via SMTP. Only used for mailto: links."""
    if not (SMTP_USER and SMTP_PASSWORD):
        logger.error("SMTP not configured; cannot apply via email.")
        return None

    to_address = job["apply_url"].replace("mailto:", "").split("?")[0]
    msg = MIMEMultipart()
    msg["From"]    = EMAIL_FROM
    msg["To"]      = to_address
    msg["Subject"] = f"Application: {job.get('role_title')} at {job.get('company')}"
    msg.attach(MIMEText(
        f"Dear Hiring Team,\n\nPlease find my application for the "
        f"{job.get('role_title')} role attached.\n\nBest regards,\nApplicant",
        "plain",
    ))
    with open(resume_path, "rb") as f:
        part = MIMEApplication(f.read(), Name=resume_path.name)
        part["Content-Disposition"] = f'attachment; filename="{resume_path.name}"'
        msg.attach(part)

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(EMAIL_FROM, [to_address], msg.as_string())
        return {"platform": "email", "confirmation_text": f"Email sent to {to_address}"}
    except smtplib.SMTPException as exc:
        logger.error("SMTP error: %s", exc)
        return None


def route(conn: sqlite3.Connection, job: dict, resume_path: Path) -> dict:
    """
    Try API → BROWSER → EMAIL in order.
    Returns dict with route_used, platform, confirmation_text (and optionally receipt_screenshot_path).
    Raises RuntimeError if all routes fail.
    """
    platform = detect_platform(job["apply_url"])

    if platform in ("greenhouse", "lever"):
        result = apply_via_api(job, resume_path)
        if result:
            return {"route_used": "API", **result}

    if platform != "email":
        result = apply_via_browser(job, resume_path)
        if result:
            return {"route_used": "BROWSER", **result}

    result = apply_via_email(job, resume_path)
    if result:
        return {"route_used": "EMAIL", **result}

    raise RuntimeError(f"All routes failed for job {job.get('job_uid')}")
