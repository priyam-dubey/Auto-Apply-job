"""
automation/internshala.py — Internshala Apply Scraper

Strategy:
  1. Load session cookies (from user paste or manual login)
  2. Search for internships/jobs matching the user's role + location
  3. For each matching posting: open → match → click Apply → fill form → submit
"""

from __future__ import annotations

import re

from automation.base_scraper import BaseScraper, human_delay, type_like_human


def _slug(text: str) -> str:
    """'Frontend Developer' → 'frontend-developer' (punctuation removed)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class IntershalaScraper(BaseScraper):

    PLATFORM = "internshala"
    BASE_URL = "https://internshala.com"
    CONFIRM_PHRASES = (
        "successfully applied", "applied successfully", "application submitted",
        "application has been submitted", "you have applied",
    )

    # ──────────────────────────────────────────────
    def _is_logged_in(self) -> bool:
        return "/student/dashboard" in (self.page.url or "")

    def login(self) -> bool:
        self._goto(f"{self.BASE_URL}/student/dashboard")
        human_delay(2, 4)

        # Cookie-based auth check
        if self._is_logged_in():
            self._log("✅ Logged in via cookies")
            return True

        if self.headless:
            self._log("❌ Not logged in and HEADLESS=true. Add fresh session cookies, "
                      "or set HEADLESS=false to log in manually.")
            return False

        self._goto(f"{self.BASE_URL}/login")
        return self._wait_for_manual_login(self._is_logged_in, "Internshala")

    # ──────────────────────────────────────────────
    def search_jobs(self) -> list[dict]:
        role = _slug(self.user_data.get("role", ""))
        # Only the first preferred location is used in the URL; "remote"/"any" mean no filter.
        first_loc = (self.user_data.get("location", "") or "").split(",")[0].strip()
        location = "" if first_loc.lower() in ("", "any", "remote", "anywhere") else _slug(first_loc)

        # Internshala URL pattern for internships
        if location:
            search_url = (
                f"{self.BASE_URL}/internships/{role}-internship-in-{location}/"
            )
        else:
            search_url = f"{self.BASE_URL}/internships/{role}-internship/"

        if not self._goto(search_url):
            return []
        human_delay(2, 4)

        jobs: list[dict] = []
        seen: set[str] = set()
        cards = self.page.query_selector_all(".internship_meta")

        for card in cards:
            try:
                title_el = card.query_selector("h3.job-internship-name a, h3.heading_4_5 a")
                company_el = card.query_selector("p.company-name")
                location_el = card.query_selector("p.location_link, p.locations span")
                link_el = card.query_selector("h3 a, a.view_detail_button")
                stipend_el = card.query_selector("span.stipend, p.stipend")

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
                    "salary": stipend_el.inner_text().strip() if stipend_el else "",
                    "description": "",
                    "experience_required": 0,
                })
            except Exception as exc:
                self._log(f"⚠️  Card parse error: {type(exc).__name__}")

        self._log(f"Found {len(jobs)} internships")
        return jobs

    # ──────────────────────────────────────────────
    def fetch_description(self, job: dict) -> None:
        if not self._open_job(job):
            return
        try:
            desc_el = self.page.query_selector("#about_the_internship, .internship_other_details")
            job["description"] = desc_el.inner_text() if desc_el else ""
        except Exception:
            job["description"] = ""

    def apply_to_job(self, job: dict) -> bool:
        if not self._open_job(job):
            return False

        # Click Apply button
        apply_btn = (
            self.page.query_selector("button#apply-button")
            or self.page.query_selector("a.btn.apply_now_btn")
            or self.page.query_selector("button:has-text('Apply Now')")
        )

        if not apply_btn:
            self._log(f"No Apply button for: {job.get('title')}")
            return False

        apply_btn.click()
        human_delay(2, 4)

        return self._fill_application_form(job)

    # ──────────────────────────────────────────────
    def _fill_application_form(self, job: dict) -> bool:
        """Fill Internshala's application form (cover letter + questions)."""
        # Cover letter textarea
        try:
            cover = self.page.query_selector("textarea#cover_letter, textarea[name='cover_letter']")
            if cover:
                cover_text = self._generate_cover_letter(job)
                type_like_human(cover, cover_text)
                human_delay(1, 2)
        except Exception as exc:
            self._log(f"⚠️  Cover letter field error: {type(exc).__name__}")

        # Custom screening questions
        questions = self.page.query_selector_all(".assessment_question textarea, .screening-question textarea")
        for q_el in questions:
            try:
                q_text = ""
                label = q_el.query_selector("xpath=preceding-sibling::label")
                if label:
                    q_text = label.inner_text().lower()

                if any(k in q_text for k in ["experience", "years"]):
                    answer = str(self.user_data.get("experience_years", "0"))
                elif any(k in q_text for k in ["notice", "join"]):
                    answer = "Immediately"
                else:
                    answer = "As per your requirements, I am happy to contribute."

                type_like_human(q_el, answer)
                human_delay(0.5, 1.5)
            except Exception as exc:
                self._log(f"⚠️  Question field error: {type(exc).__name__}")

        # Submit
        submit_btn = (
            self.page.query_selector("button[type='submit']")
            or self.page.query_selector("button:has-text('Submit')")
            or self.page.query_selector("input[type='submit']")
        )

        if submit_btn:
            return self._finalize_submit(submit_btn)

        self._log("⚠️  No submit button found")
        return False

    def _generate_cover_letter(self, job: dict) -> str:
        role = job.get("title", self.user_data.get("role", "the role"))
        company = job.get("company", "your company")
        skills = ", ".join(self.user_data.get("skills", [])[:5])
        name = self.user_data.get("name", "")
        salutation = f"Dear {company} Team," if company != "Unknown" else "Dear Hiring Team,"

        return (
            f"{salutation}\n\n"
            f"I am excited to apply for the {role} position at {company}. "
            f"With my proficiency in {skills}, I am confident I can add value to your team. "
            f"I am a quick learner, highly motivated, and eager to contribute to real-world projects.\n\n"
            f"I look forward to the opportunity to discuss my application further.\n\n"
            f"Thank you for your time and consideration.\n\n"
            f"Best regards,\n{name}"
        )
