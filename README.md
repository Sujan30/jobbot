# JobBot

An automated job application bot that watches a GitHub-hosted internship list, scores your resume fit with an LLM, generates a tailored PDF resume, and submits applications via API, headless browser, or email.

---

## How It Works

```
GitHub README (job table)
        │
        ▼
   [Watcher] ──► jobs + queue (SQLite)
                        │
                        ▼
   [Worker] ──► fit score (OpenAI) ──► tailored resume (LaTeX → PDF) ──► [Router]
                                                                               │
                                              ┌────────────────────────────────┤
                                              ▼        ▼             ▼
                                            API    Browser       Email (SMTP)
                                         (Greenhouse/Lever)  (Playwright)
```

| Component | File | Role |
|---|---|---|
| Watcher | `src/watcher.py` | Fetches GitHub README, parses job table, enqueues new jobs |
| Worker | `src/worker.py` | Claims jobs, scores fit, generates resume, routes application |
| Resume Engine | `src/resume_engine.py` | PDF/DOCX → text → OpenAI tailor → LaTeX → PDF |
| Router | `src/router.py` | API → headless browser → email fallback chain |
| Queue | `src/queue.py` | Atomic SQLite job locking and retry logic |
| DB | `src/db.py` | SQLite connection, WAL mode, incremental migrations |
| Notify | `src/notify.py` | Writes events to `notifications` table |
| Config | `src/config.py` | Reads all settings from `.env` |

---

## Prerequisites

- Python 3.11+
- MacTeX (for PDF compilation): `brew install --cask mactex` — then restart your shell so `pdflatex` is on PATH
- Chromium (for browser fallback): installed automatically after `pip install playwright`

---

## Setup

### 1. Clone and create the virtual environment

```bash
git clone <your-repo-url>
cd jobbot
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 3. Create your `.env` file

```bash
cp .env.example .env
```

Edit `.env` and fill in the required values:

```dotenv
# Path to your base resume (PDF or DOCX)
BASE_RESUME_PATH=data/resume.pdf

# OpenAI — leave blank to use stub mode (no real LLM calls)
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini
LLM_TEMPERATURE=0.3

# GitHub repo/branch to watch for job listings
GITHUB_REPO=vanshb03/Summer2026-Internships
GITHUB_BRANCH=dev
GITHUB_TOKEN=                   # optional, increases rate limit

# SMTP — only needed for mailto: apply links
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=you@gmail.com
SMTP_PASSWORD=your-app-password
EMAIL_FROM=you@gmail.com

# Optional: override the worker ID (defaults to hostname)
WORKER_ID=
```

> **Stub mode:** If `OPENAI_API_KEY` is empty the resume engine returns a stub fit score of 75 and a placeholder LaTeX body. This lets you test the full pipeline without spending API credits.

### 4. Place your base resume

Copy your resume PDF (or DOCX) to the path you set in `BASE_RESUME_PATH`:

```bash
cp /path/to/your/resume.pdf data/resume.pdf
```

### 5. Initialize the database

```bash
python3 -c "
from src.db import get_connection, run_migrations
conn = get_connection()
run_migrations(conn)
print('DB ready.')
"
```

This creates `data/jobbot.sqlite` and applies all 6 migrations (jobs, queue, applications, resume\_versions, settings, daily\_counters, notifications).

---

## Running the Components

### Watcher — fetch and ingest jobs once

```bash
python3 -m src.watcher
```

Fetches the README from GitHub, parses the markdown job table, and inserts any new jobs into the database. Prints how many new jobs were discovered. Safe to run repeatedly (idempotent).

### Worker — process one job from the queue

```bash
python3 -c "
import logging
logging.basicConfig(level=logging.INFO)
from src.db import get_connection, run_migrations
from src.worker import process_one
conn = get_connection()
run_migrations(conn)
result = process_one(conn)
print('Job attempted:', result)
"
```

### Worker — run the full loop (production mode)

```bash
python3 -m src.worker
```

Infinite loop. Every `worker_interval_seconds` (default: 120 s) it claims the next job, scores it, generates a resume, and routes the application. Ctrl+C to stop.

### Run watcher + worker together

Open two terminal tabs:

```bash
# Tab 1 — watcher (polls every 900 s by default, or just run once)
python3 -m src.watcher

# Tab 2 — worker loop
python3 -m src.worker
```

---

## Testing Each Component Individually

### Test DB connection and migrations

```bash
python3 -c "
from src.db import get_connection, run_migrations
conn = get_connection()
run_migrations(conn)
tables = conn.execute(\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()
print([t['name'] for t in tables])
"
```

Expected output includes: `schema_migrations`, `jobs`, `queue`, `applications`, `resume_versions`, `settings`, `daily_counters`, `notifications`.

### Test GitHub fetching and job parsing

```bash
python3 -c "
from src.watcher import fetch_readme, parse_jobs
md = fetch_readme()
jobs = parse_jobs(md)
print(f'Found {len(jobs)} jobs')
for j in jobs[:3]:
    print(' ', j['company'], '|', j['role_title'], '|', j['location'])
"
```

> Requires network access. Without a `GITHUB_TOKEN` you get 60 unauthenticated requests/hour.

### Test resume text extraction

```bash
python3 -c "
from src.resume_engine import load_base_resume
text = load_base_resume()
print(text[:500])
"
```

### Test fit scoring (stub or real)

```bash
python3 -c "
from src.resume_engine import load_base_resume, evaluate_fit
base = load_base_resume()
job = {'company': 'Acme', 'role_title': 'Software Engineer Intern', 'location': 'Remote', 'apply_url': 'https://example.com'}
score, reason = evaluate_fit(base, job)
print(f'Score: {score}  Reason: {reason}')
"
```

### Test resume tailoring and PDF generation

```bash
python3 -c "
import logging; logging.basicConfig(level=logging.INFO)
from src.db import get_connection, run_migrations
from src.resume_engine import generate
conn = get_connection()
run_migrations(conn)
job = {
    'company': 'TestCo', 'role_title': 'SWE Intern',
    'location': 'Remote', 'apply_url': 'https://example.com',
}
pdf = generate(conn, 'test0000', job)
print('PDF at:', pdf)
"
```

The PDF and `.tex` source will be in `artifacts/resumes/test0000/`.

> Requires `pdflatex` on PATH and (optionally) an OpenAI key. In stub mode it generates a minimal LaTeX body without calling the API.

### Test platform detection

```bash
python3 -c "
from src.router import detect_platform
urls = [
    'https://boards.greenhouse.io/acme/jobs/123',
    'https://jobs.lever.co/acme/abc',
    'https://acme.myworkdayjobs.com/apply',
    'mailto:recruiting@acme.com',
    'https://acme.com/careers',
]
for u in urls:
    print(detect_platform(u), u)
"
```

### Inspect the database

```bash
python3 -c "
from src.db import get_connection
conn = get_connection()
print('=== Jobs ===')
for r in conn.execute('SELECT job_uid, company, role_title, status, fit_score FROM jobs LIMIT 10').fetchall():
    print(dict(r))
print('=== Queue ===')
for r in conn.execute('SELECT * FROM queue LIMIT 10').fetchall():
    print(dict(r))
print('=== Settings ===')
for r in conn.execute('SELECT * FROM settings').fetchall():
    print(dict(r))
"
```

### Adjust runtime settings

Settings are stored in the `settings` table and take effect immediately without restart:

```bash
python3 -c "
from src.db import get_connection, set_setting
conn = get_connection()
set_setting(conn, 'paused', 'true')         # pause the worker
set_setting(conn, 'daily_cap', '5')          # max 5 apps per day
set_setting(conn, 'fit_threshold', '60')     # apply if score >= 60
set_setting(conn, 'worker_interval_seconds', '60')   # poll every 60 s
print('Settings updated.')
"
```

---

## Directory Structure

```
jobbot/
├── .env.example              # Template — copy to .env and fill in
├── requirements.txt
├── data/
│   ├── schema.sql            # Bootstrap migration (schema_migrations table)
│   └── jobbot.sqlite         # SQLite DB (auto-created)
├── templates/
│   └── resume.tex            # Jinja2 LaTeX template for generated resumes
├── artifacts/
│   ├── resumes/              # Generated .tex and .pdf per job_uid
│   └── receipts/             # Browser submission screenshots per job_uid
└── src/
    ├── config.py             # All env-var config
    ├── db.py                 # Connection, migrations, settings helpers
    ├── watcher.py            # GitHub README fetcher + job parser + ingestor
    ├── queue.py              # Atomic claim / release / stale-lock cleanup
    ├── resume_engine.py      # Text extract → LLM tailor → LaTeX → PDF
    ├── router.py             # API / browser / email application routing
    ├── worker.py             # Main processing loop
    └── notify.py             # Event emission to notifications table
```

---

## Settings Reference

| Key | Default | Description |
|---|---|---|
| `paused` | `false` | Set to `true` to pause the worker without killing it |
| `daily_cap` | `10` | Max applications submitted per calendar day |
| `fit_threshold` | `70` | Minimum fit score (0–100) to proceed with application |
| `lock_timeout_minutes` | `5` | Stale queue lock expiry |
| `worker_interval_seconds` | `120` | Sleep between worker cycles |
| `watcher_interval_seconds` | `900` | (Reference value) Sleep between watcher runs |

---

## Application Flow (step by step)

1. **Watcher** fetches `README.md` from the configured GitHub repo/branch
2. Parses the markdown table — skips rows with a 🔒 (closed) symbol
3. Inserts new jobs into `jobs` table with `status=NEW` and enqueues them
4. **Worker** wakes up, checks `paused` and `daily_cap`
5. Claims the next `QUEUED` or `RETRY` job with `BEGIN IMMEDIATE` (atomic)
6. Calls `evaluate_fit` — OpenAI scores your resume vs. the job (0–100)
7. If score < `fit_threshold` → marks `SKIPPED`, moves on
8. Calls `generate` — tailors resume text via OpenAI, renders LaTeX template, compiles PDF
9. Calls `route`:
   - Greenhouse/Lever → tries direct API submission first
   - Falls back to Playwright headless browser (fills name, email, uploads PDF, clicks Submit)
   - Falls back to SMTP email for `mailto:` links
10. Records the application in `applications` table (unique per `job_uid` — no double-apply)
11. Increments `daily_counters`, emits notification event, releases queue lock

---

## Troubleshooting

**`pdflatex not found`** — Install MacTeX: `brew install --cask mactex`, then open a new shell.

**`Base resume not found`** — Make sure `BASE_RESUME_PATH` in `.env` points to an existing `.pdf` or `.docx` file.

**`OPENAI_API_KEY not set`** — The bot runs in stub mode (fit score = 75, placeholder resume body). Set the key to enable real LLM tailoring.

**GitHub rate limit** — Add a `GITHUB_TOKEN` to `.env` to raise the limit from 60 to 5000 req/hr.

**Playwright not launching** — Run `playwright install chromium` after `pip install playwright`.

**No jobs discovered** — Check that `GITHUB_REPO` and `GITHUB_BRANCH` are correct and that the README contains a markdown table with `Company` and `Role`/`Position` columns.