import hashlib
import json
import logging
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from src.config import (
    BASE_RESUME_PATH,
    OPENAI_API_KEY,
    OPENAI_MODEL,
    LLM_TEMPERATURE,
    RESUMES_DIR,
    TEMPLATES_DIR,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

def load_base_resume(path: Path = None) -> str:
    """Extract plain text from PDF or DOCX base resume."""
    if path is None:
        path = BASE_RESUME_PATH
    path = Path(path)

    if not path.exists():
        raise FileNotFoundError(f"Base resume not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pdfminer.high_level import extract_text
        return extract_text(str(path)).strip()
    elif suffix == ".docx":
        from docx import Document
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    parts.append(cell.text)
        return "\n".join(parts).strip()
    else:
        raise ValueError(f"Unsupported resume format: {suffix}")


# ---------------------------------------------------------------------------
# LLM calls
# ---------------------------------------------------------------------------

_FIT_SYSTEM = (
    'You are a recruiting specialist. Score how well a candidate resume matches '
    'a job description on a scale of 0-100. '
    'Return ONLY a JSON object: {"score": <int 0-100>, "reason": "<one sentence>"}'
)

_TAILOR_SYSTEM = (
    "You are a resume editor. Tailor the provided resume for the given job. "
    "Do not fabricate experience. Return a LaTeX resume body only (no \\documentclass)."
)


def evaluate_fit(base_text: str, job_dict: dict) -> tuple[float, str]:
    """Return (score 0-100, reason). Stub returns 75.0 when no API key."""
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY not set — stub fit score 75.")
        return 75.0, "Stub: API key not configured."

    import openai
    client = openai.OpenAI(api_key=OPENAI_API_KEY)
    job_desc = json.dumps(job_dict, ensure_ascii=False)
    resp = client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=0.0,
        max_tokens=200,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _FIT_SYSTEM},
            {"role": "user", "content": f"RESUME:\n{base_text}\n\nJOB:\n{job_desc}"},
        ],
    )
    data = json.loads(resp.choices[0].message.content)
    return float(data.get("score", 0)), data.get("reason", "")


def tailor_resume(base_text: str, job_dict: dict) -> tuple[str, dict]:
    """Return (tailored_latex_body, model_meta). Stub when no API key."""
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY not set — returning stub LaTeX body.")
        body = (
            r"\section*{Experience}" + "\n"
            r"Tailored for " + job_dict.get("company", "company") + r"." + "\n"
        )
        return body, {"model": "stub", "prompt_tokens": 0, "completion_tokens": 0}

    import openai
    client = openai.OpenAI(api_key=OPENAI_API_KEY)
    job_desc = json.dumps(job_dict, ensure_ascii=False)
    resp = client.chat.completions.create(
        model=OPENAI_MODEL,
        temperature=LLM_TEMPERATURE,
        max_tokens=2000,
        messages=[
            {"role": "system", "content": _TAILOR_SYSTEM},
            {"role": "user", "content": f"RESUME:\n{base_text}\n\nJOB:\n{job_desc}"},
        ],
    )
    body = resp.choices[0].message.content
    meta = {
        "model":             resp.model,
        "prompt_tokens":     resp.usage.prompt_tokens,
        "completion_tokens": resp.usage.completion_tokens,
        "timestamp":         datetime.now(timezone.utc).isoformat(),
    }
    return body, meta


# ---------------------------------------------------------------------------
# LaTeX rendering
# ---------------------------------------------------------------------------

def _parse_sections(content: str) -> dict:
    result: dict[str, list[str]] = {}
    current = "GENERAL"
    result[current] = []
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and re.match(r"^[A-Z][A-Z\s]{1,}:?$", stripped):
            current = stripped.rstrip(":")
            result.setdefault(current, [])
        else:
            result.setdefault(current, []).append(line)
    return result


def render_latex(tailored_tex: str, template_path: Path = None) -> str:
    """Render templates/resume.tex with tailored body or sections."""
    if template_path is None:
        template_path = TEMPLATES_DIR / "resume.tex"

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        block_start_string=r"\BLOCK{",
        block_end_string="}",
        variable_start_string=r"\VAR{",
        variable_end_string="}",
        comment_start_string=r"\#{",
        comment_end_string="}",
        trim_blocks=True,
        autoescape=False,
        undefined=StrictUndefined,
    )
    sections = _parse_sections(tailored_tex)
    template = env.get_template(template_path.name)
    return template.render(sections=sections, body=tailored_tex)


def compile_pdf(tex_path: str) -> str:
    """Run pdflatex on tex_path; return path to produced PDF."""
    tex_path = Path(tex_path)
    output_dir = tex_path.parent

    if not shutil.which("pdflatex"):
        raise FileNotFoundError(
            "pdflatex not found. Install MacTeX: brew install --cask mactex"
        )

    for _ in range(2):
        result = subprocess.run(
            [
                "pdflatex",
                "-interaction=nonstopmode",
                f"-output-directory={output_dir}",
                str(tex_path),
            ],
            capture_output=True,
            text=True,
            cwd=str(output_dir),
        )
        if result.returncode != 0:
            logger.error("pdflatex failed:\n%s", result.stdout[-3000:])
            raise subprocess.CalledProcessError(
                result.returncode, "pdflatex", result.stdout
            )

    pdf_path = tex_path.with_suffix(".pdf")
    if not pdf_path.exists():
        raise FileNotFoundError("pdflatex ran but produced no PDF.")
    return str(pdf_path)


def generate(conn: sqlite3.Connection, job_uid: str, job_dict: dict) -> str:
    """Full pipeline: extract → tailor → render → compile → record. Returns pdf path."""
    base_text = load_base_resume()
    tailored_body, model_meta = tailor_resume(base_text, job_dict)
    tex_source = render_latex(tailored_body)

    output_dir = RESUMES_DIR / job_uid
    output_dir.mkdir(parents=True, exist_ok=True)

    tex_path = output_dir / "resume.tex"
    tex_path.write_text(tex_source, encoding="utf-8")

    pdf_path = compile_pdf(str(tex_path))
    sha256 = hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest()

    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO resume_versions
              (job_uid, output_tex_path, output_pdf_path, sha256, model_meta_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_uid, str(tex_path), pdf_path, sha256, json.dumps(model_meta)),
        )

    return pdf_path
