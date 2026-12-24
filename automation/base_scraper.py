"""
automation/base_scraper.py

Base class for all platform scrapers.

Key features:
  - Playwright with playwright-stealth for anti-bot evasion
  - Randomised, human-like delays between every action
  - Robust error handling: unknown fields are logged, not raised
  - Session cookie loading
  - Safety rails: per-run application cap (MAX_APPLY_PER_RUN), DRY_RUN mode,
    and "applied" is only recorded when the site actually confirms it
  - The browser is always cleaned up, even if launching it fails halfway

This tool does not solve or bypass CAPTCHAs / security checkpoints.  If a
platform shows one, the run for that platform stops and you must resolve it
manually.
"""

from __future__ import annotations

import os
import random
import time
import traceback
from abc import ABC, abstractmethod

from db.tracker import ApplicationTracker
from utils.config import env_bool, env_int
from utils.matcher import SkillMatcher


# ──────────────────────────────────────────────────────────
# Human-Like Delays
# ──────────────────────────────────────────────────────────

def human_delay(min_s: float = 1.5, max_s: float = 4.0):
    """Sleep for a random duration to mimic human timing."""
    time.sleep(random.uniform(min_s, max_s))


def micro_delay():
    """Very short pause between keystrokes."""
    time.sleep(random.uniform(0.05, 0.18))


def type_like_human(element, text: str):
    """Type text into a Playwright element char-by-char with random delays."""
    for char in text:
        element.type(char)
        micro_delay()


# URL fragments that indicate a CAPTCHA / security checkpoint.
CHALLENGE_MARKERS = ("captcha", "checkpoint", "challenge", "recaptcha")


class ChallengeDetected(Exception):
    """A CAPTCHA / security checkpoint was shown.  We never try to bypass these."""


# ──────────────────────────────────────────────────────────
class BaseScraper(ABC):
    """
    Abstract base for LinkedIn, Internshala, Unstop scrapers.

    Subclasses must implement:
      - login()        → bool (True if logged in)
      - search_jobs()  → list[dict]  each dict: title, company, url, description, ...
      - apply_to_job() → bool (True if the application flow completed)

    Subclasses may implement:
      - fetch_description(job)   fill job["description"] BEFORE scoring
      - _discard_application()   close/discard a half-filled form
    and should set ``self.last_status`` to "Applied", "Unconfirmed" or "DryRun"
    (the ``_finalize_submit`` helper does this).
    """

    PLATFORM = "base"
    # Lower-case phrases that appear on the page after a successful application.
    CONFIRM_PHRASES: tuple[str, ...] = ()
    LOGIN_TIMEOUT_S = 300
    CONFIRM_TIMEOUT_S = 8.0

    def __init__(
        self,
        user_data: dict,
        matcher: SkillMatcher,
        tracker: ApplicationTracker,
        cookies: str | None = None,
        headless: bool | None = None,
        max_applications: int | None = None,
        dry_run: bool | None = None,
        log_fn=None,
    ):
        self._log_fn = log_fn  # optional callback (e.g. the dashboard's live log)
        self.user_data = user_data
        self.matcher = matcher
        self.tracker = tracker
        self._cookie_str = cookies
        self.headless = env_bool("HEADLESS", True) if headless is None else headless
        self.max_applications = (
            env_int("MAX_APPLY_PER_RUN", 20) if max_applications is None else max_applications
        )
        self.dry_run = env_bool("DRY_RUN", False) if dry_run is None else dry_run
        self.browser = None
        self.page = None
        self._playwright = None
        self._applied_count = 0
        self._current_job_url = ""
        self.last_status = ""

    # ──────────────────────────────────
    def _launch_browser(self):
        """Launch Playwright with stealth settings (cleans up after itself on failure)."""
        from playwright.sync_api import sync_playwright
        from playwright_stealth import stealth_sync  # type: ignore

        self._playwright = sync_playwright().start()
        try:
            args = [
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--lang=en-US,en",
            ]
            # The Chromium sandbox must stay ON for normal users.  It can only be
            # used as root (e.g. inside Docker) if --no-sandbox is passed.
            running_as_root = getattr(os, "geteuid", lambda: 1)() == 0
            if running_as_root or env_bool("PLAYWRIGHT_NO_SANDBOX", False):
                args += ["--no-sandbox", "--disable-setuid-sandbox"]

            self.browser = self._playwright.chromium.launch(headless=self.headless, args=args)

            # Build the UA from the real browser version so UA and engine agree.
            major = (self.browser.version or "124").split(".")[0]
            context = self.browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{major}.0.0.0 Safari/537.36"
                ),
                locale="en-US",
                timezone_id="Asia/Kolkata",
                viewport={"width": 1366, "height": 768},
            )

            if self._cookie_str:
                self._load_cookies(context)

            self.page = context.new_page()
            stealth_sync(self.page)
        except Exception:
            self._close_browser()
            raise

    def _load_cookies(self, context):
        """Parse and inject a Cookie-Editor JSON export into the browser context."""
        import json as _json

        try:
            cookies = _json.loads(self._cookie_str)
            if isinstance(cookies, dict):
                cookies = [cookies]
            cleaned = []
            for c in cookies:
                if not isinstance(c, dict) or "name" not in c or "value" not in c:
                    continue
                item = {k: c[k] for k in ("name", "value", "domain", "path", "secure", "httpOnly") if k in c}
                # Cookie-Editor uses expirationDate; Playwright wants "expires".
                exp = c.get("expirationDate") or c.get("expires")
                if isinstance(exp, (int, float)) and exp > 0:
                    item["expires"] = exp
                ss = str(c.get("sameSite", "")).lower()
                if ss in ("lax", "strict", "none"):
                    item["sameSite"] = ss.capitalize()
                elif ss == "no_restriction":
                    item["sameSite"] = "None"
                if "domain" in item:
                    item.setdefault("path", "/")
                else:
                    base = getattr(self, "BASE_URL", "")
                    if not base:
                        continue
                    item["url"] = base
                cleaned.append(item)
            if cleaned:
                context.add_cookies(cleaned)
            else:
                self._log("⚠️  Cookie JSON contained no usable cookies")
        except Exception as exc:
            # Never echo the cookie contents.
            self._log(f"⚠️  Could not load cookies ({type(exc).__name__}) — continuing without them")

    def _close_browser(self):
        """Idempotent: safe to call after a partial launch."""
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self._playwright:
                self._playwright.stop()
        except Exception:
            pass
        self.browser = None
        self.page = None
        self._playwright = None

    # ──────────────────────────────────
    def _goto(self, url: str, timeout_ms: int = 45000) -> bool:
        """
        Navigate and wait for DOMContentLoaded.  ``networkidle`` is deliberately
        not used: sites like LinkedIn keep connections open, so it just times out.
        """
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            self._raise_if_challenge()
            return True
        except ChallengeDetected:
            raise
        except Exception as exc:
            self._log(f"⚠️  Navigation to {url} failed: {type(exc).__name__}")
            return False

    def _open_job(self, job: dict) -> bool:
        """Open a job page once (shared by description fetching and applying)."""
        if self._current_job_url == job.get("url"):
            return True
        if not self._goto(job["url"]):
            return False
        self._current_job_url = job["url"]
        human_delay(1.5, 3)
        return True

    def _raise_if_challenge(self):
        url = (self.page.url or "").lower()
        if any(marker in url for marker in CHALLENGE_MARKERS):
            raise ChallengeDetected(
                f"{self.PLATFORM}: security checkpoint / CAPTCHA at {url.split('?')[0]}. "
                "Solve it manually in a normal browser, then run again. "
                "This tool does not bypass such checks."
            )

    def _wait_for_manual_login(self, is_logged_in, label: str) -> bool:
        """
        Non-headless fallback: wait (polling) for the user to log in inside the
        browser window.  Replaces a blocking input() call, which would hang the
        Flask background thread forever.
        """
        self._log(f"🔐 Please log in to {label} in the browser window (waiting up to "
                  f"{self.LOGIN_TIMEOUT_S // 60} min) …")
        deadline = time.time() + self.LOGIN_TIMEOUT_S
        while time.time() < deadline:
            try:
                if is_logged_in():
                    return True
            except Exception:
                pass
            time.sleep(2)
        self._log("❌ Timed out waiting for manual login")
        return False

    # ──────────────────────────────────
    def _safe_fill(self, selector: str, value: str, *, label: str = "field"):
        """Fill a form field; log if not found instead of raising."""
        try:
            el = self.page.wait_for_selector(selector, timeout=5000)
            if el:
                el.fill("")
                type_like_human(el, value)
        except Exception as exc:
            self._log(f"⚠️  Unknown field [{label}] — {type(exc).__name__} — skipped")

    def _safe_click(self, selector: str, *, label: str = "button"):
        """Click an element; log if not found."""
        try:
            el = self.page.wait_for_selector(selector, timeout=5000)
            if el:
                human_delay(0.5, 1.2)
                el.click()
        except Exception as exc:
            self._log(f"⚠️  Cannot click [{label}] — {type(exc).__name__} — skipped")

    def _log(self, message: str):
        print(f"[{self.PLATFORM.upper()}] {message}")
        if self._log_fn:
            try:
                self._log_fn(f"[{self.PLATFORM}] {message}")
            except Exception:
                pass

    # ──────────────────────────────────
    def _confirmation_seen(self, timeout_s: float | None = None) -> bool:
        """Poll the page for a platform-specific 'application sent' message."""
        if not self.CONFIRM_PHRASES:
            return False
        deadline = time.time() + (self.CONFIRM_TIMEOUT_S if timeout_s is None else timeout_s)
        while True:
            try:
                text = (self.page.inner_text("body") or "").lower()
                if any(phrase in text for phrase in self.CONFIRM_PHRASES):
                    return True
            except Exception:
                pass
            if time.time() >= deadline:
                return False
            time.sleep(1)

    def _finalize_submit(self, submit_btn) -> bool:
        """
        Click the final Submit button (unless DRY_RUN) and verify the result.

        Sets ``last_status``:
          Applied      the site displayed a confirmation message
          Unconfirmed  the button was clicked but no confirmation was seen
          DryRun       DRY_RUN is on; nothing was submitted
        """
        if self.dry_run:
            self._log("🧪 DRY RUN — form filled but NOT submitted")
            self.last_status = "DryRun"
            self._safe_discard()
            return True

        human_delay(1, 2)
        submit_btn.click()
        human_delay(2, 3)
        if self._confirmation_seen():
            self.last_status = "Applied"
            self._log("📨 Submission confirmed by the website")
        else:
            self.last_status = "Unconfirmed"
            self._log("⚠️  Submit clicked but no confirmation message was detected — "
                      "please verify on the website")
        return True

    def _discard_application(self):
        """Hook: close / discard a half-filled application form."""

    def _safe_discard(self):
        try:
            self._discard_application()
        except Exception:
            pass

    # ──────────────────────────────────
    def fetch_description(self, job: dict) -> None:
        """Hook: open the job and fill ``job['description']`` (needed for skill matching)."""

    @abstractmethod
    def login(self) -> bool:
        """Authenticate (via cookies or manual login). Returns True on success."""

    @abstractmethod
    def search_jobs(self) -> list[dict]:
        """Scrape a list of job postings matching user preferences."""

    @abstractmethod
    def apply_to_job(self, job: dict) -> bool:
        """Fill (and submit unless DRY_RUN) the application. Returns True if the flow completed."""

    # ──────────────────────────────────
    def run(self) -> dict:
        """
        Orchestrate the full flow:
          1. Launch browser
          2. Login
          3. Search jobs
          4. For each job: dedupe → title check → fetch description → score → apply → track
        Returns a summary dict.
        """
        result = {"applied": 0, "unconfirmed": 0, "skipped": 0, "errors": 0,
                  "dry_run_filled": 0, "dry_run": self.dry_run}

        try:
            self._launch_browser()

            logged_in = self.login()
            if not logged_in:
                self._log("❌ Login failed — aborting")
                result["errors"] += 1
                return result

            jobs = self.search_jobs()
            self._log(f"Found {len(jobs)} jobs to evaluate")

            for job in jobs:
                if self._applied_count >= self.max_applications:
                    self._log(f"🛑 Reached the per-run cap ({self.max_applications}) — stopping")
                    break

                company, title, url = job.get("company", ""), job.get("title", ""), job.get("url", "")

                # 1. Cheap checks first: duplicates, then title relevance.
                if self.tracker.already_applied(company, title, self.PLATFORM, url):
                    self._log(f"⏭️  Already applied: {company} — {title}")
                    result["skipped"] += 1
                    continue
                if not self.matcher.title_matches(job):
                    self._log(f"⛔ SKIP — {company} | {title} | title not related to your role")
                    result["skipped"] += 1
                    continue

                try:
                    # 2. Get the description BEFORE scoring so skill matching has data.
                    self.fetch_description(job)

                    should_apply, score = self.matcher.should_apply(job)
                    self._log(self.matcher.explain(job))
                    if not should_apply:
                        result["skipped"] += 1
                        human_delay(1, 2)
                        continue

                    self.last_status = ""
                    applied = self.apply_to_job(job)
                    status = self.last_status or ("Applied" if applied else "")

                    if applied and status == "Applied":
                        self.tracker.log(company=company or "Unknown", role=title or "Unknown",
                                         platform=self.PLATFORM, job_url=url,
                                         status="Applied", notes=f"Match score: {score}")
                        result["applied"] += 1
                        self._applied_count += 1
                        self._log(f"✅ Applied: {company} — {title}")
                    elif applied and status == "Unconfirmed":
                        self.tracker.log(company=company or "Unknown", role=title or "Unknown",
                                         platform=self.PLATFORM, job_url=url,
                                         status="Unconfirmed",
                                         notes=f"Match score: {score}; no confirmation seen — verify manually")
                        result["unconfirmed"] += 1
                        self._applied_count += 1
                    elif applied and status == "DryRun":
                        result["dry_run_filled"] += 1
                        self._applied_count += 1
                    else:
                        result["skipped"] += 1  # form could not be completed safely
                except ChallengeDetected as exc:
                    self._log(f"🛑 {exc}")
                    result["errors"] += 1
                    break
                except Exception as exc:
                    self._log(f"❌ Error applying: {type(exc).__name__}: {exc}")
                    self._log(traceback.format_exc())
                    result["errors"] += 1
                    self._safe_discard()

                human_delay(3, 7)  # Pause between applications

        except ChallengeDetected as exc:
            self._log(f"🛑 {exc}")
            result["errors"] += 1
        finally:
            self._close_browser()

        return result
