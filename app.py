"""
Auto-Apply Job Tool — Main Flask Application
Handles the web dashboard, resume upload, job preferences,
and dispatches background automation workers per platform.
"""

import json
import os
import threading
import uuid
from datetime import datetime
from urllib.parse import urlsplit

from flask import Flask, jsonify, render_template, request
from werkzeug.utils import secure_filename

from utils.config import env_bool, env_int, load_env

load_env()  # must run before anything reads configuration from the environment

from automation.internshala import IntershalaScraper  # noqa: E402
from automation.linkedin import LinkedInScraper  # noqa: E402
from automation.unstop import UnstopScraper  # noqa: E402
from db.tracker import VALID_STATUSES, ApplicationTracker  # noqa: E402
from utils import ai_client  # noqa: E402
from utils.matcher import SkillMatcher  # noqa: E402
from utils.resume_parser import parse_resume  # noqa: E402
from utils.security import decrypt_cookies, encrypt_cookies, get_secret_key  # noqa: E402

# ──────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = get_secret_key()
app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024  # resume + cookie JSON; rejects huge uploads

UPLOAD_FOLDER = "resumes"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

tracker = ApplicationTracker()

# In-memory job registry: job_id → {status, log, result}
job_registry: dict[str, dict] = {}
job_lock = threading.Lock()
MAX_REMEMBERED_JOBS = 20
_active_job_id: str | None = None   # only one automation run at a time


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _new_job_id() -> str:
    return str(uuid.uuid4())


def _update_job(job_id: str, **kwargs):
    with job_lock:
        job_registry[job_id].update(kwargs)


def _append_log(job_id: str, message: str):
    with job_lock:
        job_registry[job_id]["log"].append(
            f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
        )


def _prune_jobs():
    """Keep memory bounded: forget the oldest finished jobs."""
    with job_lock:
        finished = [jid for jid, j in job_registry.items() if j["status"] in ("done", "error")]
        for jid in finished[:-MAX_REMEMBERED_JOBS]:
            job_registry.pop(jid, None)


def _short_error(exc: Exception) -> str:
    """One-line, length-limited error text for the dashboard."""
    first = (str(exc).splitlines() or [""])[0][:300]
    return f"{type(exc).__name__}: {first}" if first else type(exc).__name__


# ──────────────────────────────────────────────
# Background worker
# ──────────────────────────────────────────────

SCRAPERS = {
    "linkedin": LinkedInScraper,
    "internshala": IntershalaScraper,
    "unstop": UnstopScraper,
}


def _run_automation(job_id: str, user_data: dict, platforms: list[str], dry_run: bool):
    """Runs in a background thread.  One scraper per platform."""
    global _active_job_id
    try:
        _update_job(job_id, status="running")
        if dry_run:
            _append_log(job_id, "🧪 DRY RUN: forms will be filled but nothing will be submitted")

        # Parse resume skills (keyword matching, plus optional AI via Gemini)
        resume_path = user_data.get("resume_path", "")
        if resume_path:
            _append_log(job_id, "Parsing resume …")
        parsed_skills = parse_resume(resume_path, log=lambda m: _append_log(job_id, m))
        _append_log(job_id, f"Detected skills: {', '.join(parsed_skills) or '(none)'}")

        matcher = SkillMatcher(user_skills=parsed_skills, user_prefs=user_data)

        remaining = env_int("MAX_APPLY_PER_RUN", 20)  # cap shared by all platforms in this run

        for platform in platforms:
            if remaining <= 0:
                _append_log(job_id, "🛑 Per-run application cap reached — remaining platforms skipped")
                break
            ScraperClass = SCRAPERS.get(platform)
            if not ScraperClass:
                _append_log(job_id, f"⚠️  Unknown platform: {platform} — skipped")
                continue

            _append_log(job_id, f"▶  Starting {platform} automation …")

            # Load saved cookies for this platform (if any)
            cookies_enc = user_data.get(f"{platform}_cookies", "")
            cookies = decrypt_cookies(cookies_enc) if cookies_enc else None
            if cookies_enc and not cookies:
                _append_log(job_id, f"⚠️  Could not decrypt {platform} cookies — continuing without them")

            scraper = ScraperClass(
                user_data=user_data,
                matcher=matcher,
                tracker=tracker,
                cookies=cookies,
                max_applications=remaining,
                dry_run=dry_run,
                log_fn=lambda m: _append_log(job_id, m),
            )

            try:
                result = scraper.run()
                remaining -= (
                    result.get("applied", 0)
                    + result.get("unconfirmed", 0)
                    + result.get("dry_run_filled", 0)
                )
                _append_log(
                    job_id,
                    f"✅ {platform}: {result.get('applied', 0)} confirmed, "
                    f"{result.get('unconfirmed', 0)} unconfirmed, "
                    f"{result.get('dry_run_filled', 0)} dry-run, "
                    f"{result.get('skipped', 0)} skipped, {result.get('errors', 0)} errors",
                )
            except Exception as exc:
                # Exception text from Playwright never contains cookies or API keys.
                _append_log(job_id, f"❌ {platform} failed: {_short_error(exc)}")

        _update_job(job_id, status="done")
        _append_log(job_id, "All platforms finished.")
    except Exception as exc:  # never leave the UI stuck on "running"
        _update_job(job_id, status="error")
        _append_log(job_id, f"❌ Run aborted: {_short_error(exc)}")
    finally:
        with job_lock:
            if _active_job_id == job_id:
                _active_job_id = None
        _prune_jobs()


# ──────────────────────────────────────────────
# Request hygiene
# ──────────────────────────────────────────────

@app.before_request
def _same_origin_only():
    """Reject cross-site state-changing requests (a web page you visit must not be able
    to start the bot via http://localhost:5000)."""
    if request.method in ("POST", "PATCH", "PUT", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            return jsonify({"error": "Cross-origin request rejected."}), 403


def _validate_cookie_json(raw: str, label: str):
    """Return an error string if ``raw`` is non-empty and not a JSON list/object."""
    if not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return f"{label} cookies must be valid JSON (use Cookie-Editor → Export → JSON)."
    if not isinstance(parsed, (list, dict)):
        return f"{label} cookies must be a JSON list of cookie objects."
    return None


# ──────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("dashboard.html")


@app.route("/api/status")
def api_status():
    """Non-sensitive configuration summary (never returns keys)."""
    return jsonify({
        "ai_enabled": ai_client.is_enabled(),
        "ai_provider": ai_client.get_provider(),
        "ai_model": ai_client.model_name(),
        "headless": env_bool("HEADLESS", True),
        "dry_run_default": env_bool("DRY_RUN", False),
        "max_apply_per_run": env_int("MAX_APPLY_PER_RUN", 20),
    })


@app.route("/api/submit", methods=["POST"])
def submit():
    """Accept form data + resume, kick off background worker."""
    global _active_job_id

    role = request.form.get("role", "").strip()
    skills_raw = request.form.get("skills", "")
    salary = request.form.get("salary", "").strip()
    location = request.form.get("location", "").strip()
    experience = request.form.get("experience", "0").strip()
    education = request.form.get("education", "").strip()
    platforms = request.form.getlist("platforms")
    dry_run = env_bool("DRY_RUN", False) or request.form.get("dry_run") in ("on", "true", "1")

    if not role or not platforms:
        return jsonify({"error": "Role and at least one platform are required."}), 400
    unknown = [p for p in platforms if p not in SCRAPERS]
    if unknown:
        return jsonify({"error": f"Unknown platform(s): {', '.join(unknown)}"}), 400

    # Session cookies (optional, pasted by user)
    cookies_raw = {p: request.form.get(f"{p}_cookies", "") for p in SCRAPERS}
    for p, raw in cookies_raw.items():
        err = _validate_cookie_json(raw, p.capitalize())
        if err:
            return jsonify({"error": err}), 400

    # Save resume (PDF only, sanitised file name, magic-byte check)
    resume_file = request.files.get("resume")
    resume_path = ""
    if resume_file and resume_file.filename:
        safe = secure_filename(resume_file.filename)
        if not safe.lower().endswith(".pdf"):
            return jsonify({"error": "Resume must be a PDF file."}), 400
        head = resume_file.stream.read(5)
        resume_file.stream.seek(0)
        if head != b"%PDF-":
            return jsonify({"error": "That file does not look like a valid PDF."}), 400
        resume_path = os.path.join(UPLOAD_FOLDER, f"{uuid.uuid4()}_{safe}")
        resume_file.save(resume_path)

    try:
        user_data = {
            "name": request.form.get("name", "").strip(),
            "phone": request.form.get("phone", "").strip(),
            "linkedin_url": request.form.get("linkedin_url", "").strip(),
            "portfolio_url": request.form.get("portfolio_url", "").strip(),
            "role": role,
            "skills": [s.strip() for s in skills_raw.split(",") if s.strip()],
            "salary": salary,
            "location": location,
            "experience_years": int(experience) if experience.isdigit() else 0,
            "education": education,
            "resume_path": resume_path,
            "platforms": platforms,
        }
        for p, raw in cookies_raw.items():
            user_data[f"{p}_cookies"] = encrypt_cookies(raw) if raw.strip() else ""
    except RuntimeError as exc:  # cryptography missing
        return jsonify({"error": str(exc)}), 500

    # Only one run at a time: two browsers on the same account would collide.
    job_id = _new_job_id()
    with job_lock:
        if _active_job_id is not None:
            return jsonify({"error": "A run is already in progress. Wait for it to finish."}), 409
        _active_job_id = job_id
        job_registry[job_id] = {
            "status": "queued",
            "log": [],
            "started_at": datetime.now().isoformat(),
        }

    # Persist user profile (owner-only permissions; contains personal data + encrypted cookies)
    try:
        fd = os.open("user_data.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(user_data, fh, indent=4)
    except OSError:
        pass  # non-fatal: the run does not depend on this file

    t = threading.Thread(
        target=_run_automation,
        args=(job_id, user_data, platforms, dry_run),
        daemon=True,
    )
    t.start()

    return jsonify({"job_id": job_id, "dry_run": dry_run, "message": "Automation started in background."})


@app.route("/api/job/<job_id>")
def job_status(job_id: str):
    """Poll endpoint for frontend progress display."""
    with job_lock:
        job = job_registry.get(job_id)
        snapshot = None if job is None else {**job, "log": list(job["log"])}
    if snapshot is None:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(snapshot)


@app.route("/api/applications")
def list_applications():
    """Return all tracked applications from DB."""
    return jsonify(tracker.get_all())


@app.route("/api/applications/<int:app_id>", methods=["PATCH"])
def update_application(app_id: int):
    """Manually update status of an application."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object body required"}), 400
    new_status = data.get("status")
    if not new_status:
        return jsonify({"error": "status required"}), 400
    if new_status not in VALID_STATUSES:
        return jsonify({"error": f"status must be one of: {', '.join(sorted(VALID_STATUSES))}"}), 400
    if not tracker.update_status(app_id, new_status):
        return jsonify({"error": "Application not found"}), 404
    return jsonify({"ok": True})


if __name__ == "__main__":
    # Bind to localhost only by default; the Werkzeug debugger allows code execution,
    # so debug mode is opt-in (FLASK_DEBUG=true) and never on by default.
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=env_int("PORT", 5000),
        debug=env_bool("FLASK_DEBUG", False),
    )
