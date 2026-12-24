"""
automation/unstop.py — Unstop (formerly Dare2Compete) Job Scraper

Strategy:
  1. Cookie-based auth
  2. Search jobs by role keyword
  3. Match → Apply → Fill form → Submit
"""

from __future__ import annotations

from urllib.parse import quote_plus

from automation.base_scraper import BaseScraper, human_delay, type_like_human


class UnstopScraper(BaseScraper):

    PLATFORM = "unstop"
    BASE_URL = "https://unstop.com"
    CONFIRM_PHRASES = (
        "successfully applied", "applied successfully", "application submitted",
        "application has been submitted", "you have applied",
    )

    # ──────────────────────────────────────────────
    def _is_logged_in(self) -> bool:
        return "/dashboard" in (self.page.url or "")

    def login(self) -> bool:
        self._goto(f"{self.BASE_URL}/dashboard")
        human_delay(2, 4)

        if self._is_logged_in():
            self._log("✅ Logged in via cookies")
            return True

        if self.headless:
            self._log("❌ Not logged in and HEADLESS=true. Add fresh session cookies, "
                      "or set HEADLESS=false to log in manually.")
            return False

        self._goto(f"{self.BASE_URL}/login")
        return self._wait_for_manual_login(self._is_logged_in, "Unstop")

    # ──────────────────────────────────────────────
    def search_jobs(self) -> list[dict]:
        role = self.user_data.get("role", "")
        search_url = f"{self.BASE_URL}/jobs?q={quote_plus(role)}&type=job"
        if not self._goto(search_url):
            return []
        human_delay(2, 4)

        jobs: list[dict] = []
        seen: set[str] = set()

        cards = self.page.query_selector_all(".job-card, .opportunity--wrapper")
        for card in cards:
            try:
                title_el = card.query_selector(".title, h2.truncate")
                company_el = card.query_selector(".company-name, .org-name")
                location_el = card.query_selector(".location, .job-location")
                link_el = card.query_selector("a[href]")

                href = (link_el.get_attribute("href") if link_el else "") or ""
                if not href:
                    continue
                job_url = href if href.startswith("http") else f"{self.BASE_URL}{href}"
                if job_url in seen:
                    continue
                seen.add(job_url)

                jobs.append({
                    "title": title_el.inner_text().strip() if title_el else "Unknown",
                    "company": company_el.inner_text().strip() if company_el else "Unknown",
                    "location": location_el.inner_text().strip() if location_el else "",
                    "url": job_url,
                    "description": "",
                    "experience_required": 0,
                })
            except Exception as exc:
                self._log(f"⚠️  Card parse error: {type(exc).__name__}")

        self._log(f"Found {len(jobs)} jobs on Unstop")
        return jobs

    # ──────────────────────────────────────────────
    def fetch_description(self, job: dict) -> None:
        if not self._open_job(job):
            return
        try:
            desc_el = self.page.query_selector(".job-description, .description-section")
            job["description"] = desc_el.inner_text() if desc_el else ""
        except Exception:
            job["description"] = ""

    def apply_to_job(self, job: dict) -> bool:
        if not self._open_job(job):
            return False

        apply_btn = (
            self.page.query_selector("button:has-text('Apply')")
            or self.page.query_selector("a:has-text('Apply Now')")
        )

        if not apply_btn:
            self._log(f"No Apply button for: {job.get('title')}")
            return False

        apply_btn.click()
        human_delay(2, 4)

        return self._fill_application_form()

    def _fill_application_form(self) -> bool:
        # Fill basic profile fields if shown
        inputs = self.page.query_selector_all("input[type='text'], textarea")
        for inp in inputs:
            try:
                placeholder = (inp.get_attribute("placeholder") or "").lower()
                if "experience" in placeholder or "years" in placeholder:
                    type_like_human(inp, str(self.user_data.get("experience_years", "0")))
                elif "cover" in placeholder or "about" in placeholder:
                    type_like_human(inp, "I am excited about this opportunity and believe my skills are a great fit.")
                human_delay(0.3, 0.8)
            except Exception as exc:
                self._log(f"⚠️  Field error: {type(exc).__name__}")

        submit_btn = (
            self.page.query_selector("button[type='submit']")
            or self.page.query_selector("button:has-text('Submit')")
        )

        if submit_btn:
            return self._finalize_submit(submit_btn)

        self._log("⚠️  No submit button found on Unstop")
        return False
