"""
automation/linkedin.py — LinkedIn Easy Apply Scraper

Strategy:
  1. Load cookies if available; else (non-headless only) wait for manual login
  2. Navigate to Jobs, search by role + location
  3. Apply "Easy Apply" filter
  4. For each matching job: open → score → fill multi-step form → submit

NOTE: LinkedIn's User Agreement prohibits automated access.  Using this module
can get your account restricted.  CSS selectors below are best-effort and may
need updating whenever LinkedIn changes its markup.

Safety behaviour: if a form asks a question this tool cannot answer from your
profile (unknown required text field, dropdown, or radio group), the
application is abandoned and discarded — it never guesses an answer.
"""

from __future__ import annotations

from urllib.parse import quote_plus, urlsplit

from automation.base_scraper import BaseScraper, human_delay, type_like_human


class LinkedInScraper(BaseScraper):

    PLATFORM = "linkedin"
    BASE_URL = "https://www.linkedin.com"
    CONFIRM_PHRASES = ("application sent", "your application was sent")

    # ──────────────────────────────────────────────
    def _is_logged_in(self) -> bool:
        return "/feed" in (self.page.url or "") or bool(self.page.query_selector("nav.global-nav"))

    def login(self) -> bool:
        self._goto(f"{self.BASE_URL}/feed/")
        human_delay(2, 3)

        if self._is_logged_in():
            self._log("✅ Logged in via cookies")
            return True

        if self.headless:
            self._log("❌ Cookie login failed and HEADLESS=true. Add fresh session cookies, "
                      "or set HEADLESS=false to log in manually.")
            return False

        self._goto(f"{self.BASE_URL}/login")
        return self._wait_for_manual_login(self._is_logged_in, "LinkedIn")

    # ──────────────────────────────────────────────
    def search_jobs(self) -> list[dict]:
        role = self.user_data.get("role", "")
        location = self.user_data.get("location", "")

        search_url = (
            f"{self.BASE_URL}/jobs/search/"
            f"?keywords={quote_plus(role)}"
            f"&location={quote_plus(location)}"
            f"&f_LF=f_AL"          # Easy Apply filter
        )
        if not self._goto(search_url):
            return []
        human_delay(3, 5)

        jobs: list[dict] = []
        seen: set[str] = set()

        for page_num in range(1, 4):  # Scrape up to 3 pages
            self._log(f"Scraping results page {page_num} …")
            try:
                self.page.wait_for_selector("ul.jobs-search-results__list", timeout=15000)
            except Exception:
                self._log("⚠️  Results list not found (not logged in, or LinkedIn changed its markup)")
            cards = self.page.query_selector_all("ul.jobs-search-results__list > li")

            for card in cards:
                try:
                    title_el = card.query_selector("span[aria-hidden='true']")
                    company_el = card.query_selector("span.job-card-container__primary-description")
                    location_el = card.query_selector("li.job-card-container__metadata-item")
                    link_el = card.query_selector("a.job-card-list__title")

                    if not title_el or not link_el:
                        continue

                    href = link_el.get_attribute("href") or ""
                    if not href:
                        continue
                    job_url = href if href.startswith("http") else f"{self.BASE_URL}{href}"
                    parts = urlsplit(job_url)
                    job_url = f"{parts.scheme}://{parts.netloc}{parts.path}"  # drop tracking params
                    if job_url in seen:
                        continue
                    seen.add(job_url)

                    jobs.append({
                        "title": title_el.inner_text().strip(),
                        "company": company_el.inner_text().strip() if company_el else "Unknown",
                        "location": location_el.inner_text().strip() if location_el else "",
                        "url": job_url,
                        "description": "",       # fetched by fetch_description()
                        "experience_required": 0,
                    })
                except Exception as exc:
                    self._log(f"⚠️  Error parsing card: {type(exc).__name__}")

            # Go to next page
            next_btn = self.page.query_selector("button[aria-label='View next page']")
            if next_btn and next_btn.is_enabled():
                next_btn.click()
                human_delay(3, 6)
            else:
                break

        self._log(f"Total jobs found: {len(jobs)}")
        return jobs

    # ──────────────────────────────────────────────
    def fetch_description(self, job: dict) -> None:
        if not self._open_job(job):
            return
        try:
            desc_el = self.page.query_selector("div.jobs-description-content__text")
            job["description"] = desc_el.inner_text() if desc_el else ""
        except Exception:
            job["description"] = ""

    def apply_to_job(self, job: dict) -> bool:
        """Open the job page and run the Easy Apply flow."""
        if not self._open_job(job):
            return False

        easy_apply_btn = (
            self.page.query_selector("button.jobs-apply-button--top-card")
            or self.page.query_selector("button.jobs-apply-button")
        )
        if not easy_apply_btn:
            self._log(f"No Easy Apply button for {job.get('title')}")
            return False

        easy_apply_btn.click()
        human_delay(1.5, 3)
        return self._fill_easy_apply_form()

    # ──────────────────────────────────────────────
    def _fill_easy_apply_form(self) -> bool:
        """Navigate through the multi-step Easy Apply modal and submit."""
        max_steps = 10  # Safety limit

        for step in range(max_steps):
            self._log(f"Easy Apply step {step + 1}")
            human_delay(1, 2)

            submit_btn = self.page.query_selector("button[aria-label='Submit application']")
            if submit_btn:
                return self._finalize_submit(submit_btn)

            if not self._fill_visible_fields():
                self._log("⚠️  The form asks something I can't answer from your profile — "
                          "skipping this job (nothing was submitted)")
                self._safe_discard()
                return False

            next_btn = (
                self.page.query_selector("button[aria-label='Continue to next step']")
                or self.page.query_selector("button[aria-label='Review your application']")
                or self.page.query_selector("button:has-text('Next')")
                or self.page.query_selector("button:has-text('Continue')")
                or self.page.query_selector("button:has-text('Review')")
            )
            if not next_btn:
                self._log("⚠️  No Next/Submit button found — abandoning this application")
                self._safe_discard()
                return False

            next_btn.click()
            human_delay(1.5, 3)

            if self.page.query_selector(".artdeco-inline-feedback--error"):
                self._log("⚠️  The form reported a validation error — abandoning this application")
                self._safe_discard()
                return False

        self._log("⚠️  Exceeded max form steps")
        self._safe_discard()
        return False

    # ──────────────────────────────────────────────
    @staticmethod
    def _is_required(el) -> bool:
        try:
            return (el.get_attribute("required") is not None
                    or el.get_attribute("aria-required") == "true")
        except Exception:
            return False

    def _value_for_hint(self, hint: str) -> str:
        """Map a field label to a value from the user's profile ('' = unknown)."""
        ud = self.user_data
        if any(k in hint for k in ("phone", "mobile", "contact")):
            return ud.get("phone", "")
        if any(k in hint for k in ("city", "location")):
            return (ud.get("location", "") or "").split(",")[0].strip()
        if any(k in hint for k in ("experience", "years")):
            return str(ud.get("experience_years", "0"))
        if any(k in hint for k in ("salary", "expected", "ctc")):
            return ud.get("salary", "")
        if "linkedin" in hint:
            return ud.get("linkedin_url", "")
        if any(k in hint for k in ("github", "portfolio", "website")):
            return ud.get("portfolio_url", "")
        return ""

    def _fill_visible_fields(self) -> bool:
        """
        Fill the fields of the current step from the user's profile.
        Returns False if a REQUIRED question cannot be answered truthfully.
        """
        # Text inputs / textareas
        for inp in self.page.query_selector_all("input[type='text'], input[type='number'], textarea"):
            try:
                if (inp.input_value() or "").strip():
                    continue  # already pre-filled by LinkedIn — keep it
                label = self._get_label_for(inp)
                placeholder = inp.get_attribute("placeholder") or ""
                hint = (label or placeholder or inp.get_attribute("aria-label") or "").lower()
                value = self._value_for_hint(hint)
                if value:
                    type_like_human(inp, value)
                elif self._is_required(inp):
                    self._log(f"⚠️  Required field I can't fill: [{label or placeholder or 'unlabelled'}]")
                    return False
                else:
                    self._log(f"ℹ️  Optional field left blank: [{label or placeholder or 'unlabelled'}]")
            except Exception as exc:
                self._log(f"⚠️  Field error: {type(exc).__name__}")

        # Dropdowns: never guess.  Accept only an already-selected real value.
        for sel in self.page.query_selector_all("select"):
            try:
                current = (sel.input_value() or "").strip().lower()
                if current and not current.startswith("select"):
                    continue
                if self._is_required(sel):
                    self._log("⚠️  Required dropdown I can't answer")
                    return False
            except Exception as exc:
                self._log(f"⚠️  Dropdown error: {type(exc).__name__}")

        # Radio groups: required + nothing chosen = a question we can't answer.
        for fs in self.page.query_selector_all("fieldset"):
            try:
                radios = fs.query_selector_all("input[type='radio']")
                if radios and not any(r.is_checked() for r in radios) and any(self._is_required(r) for r in radios):
                    self._log("⚠️  Required multiple-choice question I can't answer")
                    return False
            except Exception as exc:
                self._log(f"⚠️  Radio error: {type(exc).__name__}")

        return True

    def _discard_application(self):
        """Close the Easy Apply modal and confirm discarding the draft."""
        dismiss = self.page.query_selector("button[aria-label='Dismiss']")
        if dismiss:
            dismiss.click()
            human_delay(0.8, 1.5)
            confirm = (
                self.page.query_selector("button[data-control-name='discard_application_confirm_btn']")
                or self.page.query_selector("button:has-text('Discard')")
            )
            if confirm:
                confirm.click()
                human_delay(0.5, 1)

    def _get_label_for(self, element) -> str:
        """Try to find the <label> text associated with an input element."""
        try:
            elem_id = element.get_attribute("id") or ""
            if elem_id:
                label_el = self.page.query_selector(f"label[for='{elem_id}']")
                if label_el:
                    return label_el.inner_text().strip()
        except Exception:
            pass
        return ""
