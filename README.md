# Auto-Apply Architect 🚀

A local job-application assistant with:

- **Dashboard** — profile, resume upload (used for skill extraction), job preferences
- **Matching engine** — deterministic 0–100 scoring of each job against your role/skills/location
- **Automation** — Playwright + stealth for LinkedIn (Easy Apply), Internshala, Unstop
- **Tracker** — SQLite log of every application, with duplicate prevention
- **Optional AI** — Gemini (free tier) can extract extra skills from your resume. **Everything works without it.**
- **Security** — Fernet-encrypted cookie storage, secrets from `.env`, localhost-only server

> ⚠️ **Read first**
> - LinkedIn's (and some other sites') terms prohibit automated access. Your account can be restricted. Use at your own risk, with your own account, in small batches.
> - The site selectors are best-effort and **can break whenever a site changes its markup**. Always do a **dry run** first.
> - The tool does **not** solve or bypass CAPTCHAs / security checkpoints. If one appears, that platform's run stops and you must resolve it manually.
> - The tool **does not upload your resume** to job sites. It relies on the resume already attached to your account profile there. The PDF you upload in the dashboard is only used to detect your skills.
> - Screening questions it cannot answer from your profile make LinkedIn applications be skipped. Internshala/Unstop use templated answers — review with a dry run.

## Setup

Tested on Python 3.12.

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
playwright install-deps chromium   # Linux only
cp .env.example .env               # Windows: copy .env.example .env
python app.py
```

Open **http://127.0.0.1:5000**.

Optional: `pip install -r requirements-dev.txt && python -m pytest` runs the test suite (no browser or network needed).

## Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `SECRET_KEY` | auto-generated into `.flask_secret` | Encrypts saved session cookies |
| `GEMINI_API_KEY` | _(empty)_ | Enables AI skill extraction (free tier) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | A free-tier Gemini model |
| `AI_PROVIDER` | auto | `gemini`, `openai` (legacy, paid) or `none` |
| `HEADLESS` | `true` | `false` shows the browser (needed for manual login) |
| `MAX_APPLY_PER_RUN` | `20` | Cap across all platforms per run |
| `DRY_RUN` | `false` | Fill forms but never click the final submit |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | Server binding (keep it on localhost) |
| `FLASK_DEBUG` | `false` | Werkzeug debugger = remote code execution if exposed |

## Getting a free Gemini API key

1. Go to **https://aistudio.google.com/apikey** and sign in with a Google account.
2. Click **Create API key** and copy it.
3. Put it in your `.env` file: `GEMINI_API_KEY=your-key` (never in code, never commit `.env`).
4. Restart the app. The dashboard log will show AI extraction results; `GET /api/status` shows whether AI is enabled (it never returns the key).

Things to know (from Google's official docs):
- Only some models are free. `gemini-3.5-flash-lite` (the default), `gemini-3.1-flash-lite`, `gemini-3.6-flash` and `gemini-3.8-flash` list free input/output on the free tier; `gemini-4-carbon`, `gemini-4-neon` and the Pro models do not. The app refuses to call known paid-only models.
- Rate limits are per **project**, differ per model and are shown in your own Google AI Studio dashboard; daily quotas reset at midnight Pacific time. When a limit is hit the app logs it and continues with keyword matching.
- **Privacy:** on the free tier Google states that your content may be used to improve its products. Your resume text (first ~4,000 characters) is sent to Gemini when AI is enabled. If that is not acceptable, leave the key empty or set `AI_PROVIDER=none`.
- AI results are cached by resume hash (`db/ai_cache.json`), so re-running with the same resume makes no API calls.

## How to use

1. **Fill your profile** (name, phone, role, skills, location, experience, resume PDF).
2. **Select platforms.**
3. **Add session cookies** (recommended): log in in Chrome, export with *Cookie-Editor → Export → JSON*, paste into the matching box. Cookies are encrypted at rest. Alternatively set `HEADLESS=false` and log in manually in the browser window (the tool waits up to 5 minutes).
4. Tick **Dry run** the first time, then **Start**.
5. Watch the live log. Results appear in *Application History*.

### What gets recorded

| Status | Meaning |
|---|---|
| `Applied` | The website displayed a confirmation message |
| `Unconfirmed` | Submit was clicked but no confirmation was detected — **check the site manually** |
| _(nothing)_ | Skipped, form couldn't be completed safely, or dry run |

## Matching

`utils/matcher.py` scores 0–100: role-title overlap 40, skill overlap with the job description 40, location 10, experience 10. A job is applied to only if the title shares a word with your role **and** score ≥ 40 (`min_score`). The job description is fetched *before* scoring.

## Project structure

```
app.py                  Flask server + background orchestrator
automation/             base_scraper.py, linkedin.py, internshala.py, unstop.py
utils/                  matcher.py, resume_parser.py, ai_client.py, security.py, config.py
db/tracker.py           SQLite tracker
templates/dashboard.html
tests/                  pytest suite (fake browser objects; no network)
```

## Adding a platform

1. Create `automation/my_platform.py` extending `BaseScraper` (implement `login()`, `search_jobs()`, `apply_to_job()`; optionally `fetch_description()`; set `CONFIRM_PHRASES`).
2. Register it in `SCRAPERS` in `app.py`, add a checkbox (and cookie box) to `templates/dashboard.html`.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Executable doesn't exist` | Run `playwright install chromium` |
| `No module named 'pkg_resources'` | `pip install "setuptools<81"` (already in requirements.txt) |
| "Cookie login failed" | Re-export cookies (they expire); or `HEADLESS=false` and log in manually |
| Security checkpoint / CAPTCHA | Solve it in a normal browser, then retry |
| "Gemini rejected the API key" | Re-check `GEMINI_API_KEY`; create a new key in AI Studio |
| "quota or rate limit reached" | Wait; the app continues without AI |
| Nothing found / all skipped | Selectors may be outdated — see the log; try `HEADLESS=false` |

## Legal & ethical disclaimer

Use only for **your own job applications**, with **your own account**, and review each platform's Terms of Service. The authors are not responsible for account restrictions.
