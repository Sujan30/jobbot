import os
import socket
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).parent.parent.resolve()

DB_PATH          = Path(os.getenv("DB_PATH", str(PROJECT_ROOT / "data" / "jobbot.sqlite")))
BASE_RESUME_PATH = Path(os.getenv("BASE_RESUME_PATH", ""))
ARTIFACTS_DIR    = PROJECT_ROOT / "artifacts"
RESUMES_DIR      = ARTIFACTS_DIR / "resumes"
RECEIPTS_DIR     = ARTIFACTS_DIR / "receipts"
TEMPLATES_DIR    = PROJECT_ROOT / "templates"

OPENAI_API_KEY  = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL    = os.getenv("OPENAI_MODEL", os.getenv("LLM_MODEL", "gpt-4o-mini"))
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.3"))

GITHUB_REPO    = os.getenv("GITHUB_REPO", "vanshb03/Summer2026-Internships")
GITHUB_BRANCH  = os.getenv("GITHUB_BRANCH", "dev")
GITHUB_TOKEN   = os.getenv("GITHUB_TOKEN", "")

SMTP_HOST     = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT     = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER     = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_FROM    = os.getenv("EMAIL_FROM", SMTP_USER)

WORKER_ID = os.getenv("WORKER_ID", socket.gethostname())
