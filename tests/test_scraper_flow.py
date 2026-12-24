"""Flow tests for the scrapers using fake Playwright objects (no real browser or network)."""
import pytest

from automation import base_scraper
from automation.base_scraper import BaseScraper, ChallengeDetected
from automation.linkedin import LinkedInScraper
from db.tracker import ApplicationTracker
from utils.matcher import SkillMatcher


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(base_scraper.time, "sleep", lambda s: None)


class El:
    def __init__(self, value="", attrs=None, text="", checked=False):
        self.value, self.attrs, self.text, self.checked = value, attrs or {}, text, checked
        self.typed, self.clicked = "", False
    def input_value(self): return self.value
    def get_attribute(self, n): return self.attrs.get(n)
    def type(self, ch): self.typed += ch
    def fill(self, v): self.value = v
    def click(self): self.clicked = True
    def is_checked(self): return self.checked
    def inner_text(self): return self.text
    def query_selector_all(self, sel): return self.children if hasattr(self, "children") else []
    def is_enabled(self): return True


class Page:
    def __init__(self, selectors=None, body=""):
        self.selectors, self.body, self.url = selectors or {}, body, "https://x/"
    def query_selector(self, sel):
        v = self.selectors.get(sel)
        return v[0] if isinstance(v, list) and v else (None if isinstance(v, list) else v)
    def query_selector_all(self, sel): return list(self.selectors.get(sel, []))
    def inner_text(self, sel): return self.body


def make_li(page, **ud):
    s = LinkedInScraper(user_data={"phone": "999", "location": "Pune, Remote", "experience_years": 2, **ud},
                        matcher=None, tracker=None, headless=True, dry_run=False)
    s.page = page
    s.CONFIRM_TIMEOUT_S = 0
    return s


# ── LinkedIn form handling ─────────────────────────────────────────────────
def test_linkedin_fills_known_fields_and_keeps_prefilled():
    phone = El(attrs={"aria-label": "Mobile phone number"})
    prefilled = El(value="India (+91)", attrs={"aria-label": "Phone country code"})
    s = make_li(Page({"input[type='text'], input[type='number'], textarea": [phone, prefilled]}))
    assert s._fill_visible_fields() is True
    assert phone.typed == "999" and prefilled.typed == ""


def test_linkedin_unknown_required_text_field_aborts_instead_of_guessing():
    q = El(attrs={"aria-label": "Do you have a security clearance?", "required": ""})
    s = make_li(Page({"input[type='text'], input[type='number'], textarea": [q]}))
    assert s._fill_visible_fields() is False and q.typed == ""


def test_linkedin_unknown_optional_field_left_blank():
    q = El(attrs={"aria-label": "Nickname"})
    s = make_li(Page({"input[type='text'], input[type='number'], textarea": [q]}))
    assert s._fill_visible_fields() is True and q.typed == ""


def test_linkedin_required_dropdown_is_never_auto_selected():
    sel = El(value="Select an option", attrs={"required": ""})
    sel.select_option = lambda **k: (_ for _ in ()).throw(AssertionError("must not select"))
    s = make_li(Page({"select": [sel]}))
    assert s._fill_visible_fields() is False


def test_linkedin_required_unanswered_radio_aborts():
    fs = El(); fs.children = [El(attrs={"required": ""}), El(attrs={"required": ""})]
    s = make_li(Page({"fieldset": [fs]}))
    assert s._fill_visible_fields() is False


def test_linkedin_submit_confirmed_vs_unconfirmed_vs_dryrun():
    btn = El()
    sel = {"button[aria-label='Submit application']": btn}
    s = make_li(Page(sel, body="Your application was sent to Acme"))
    assert s._fill_easy_apply_form() and s.last_status == "Applied" and btn.clicked

    btn = El(); s = make_li(Page({"button[aria-label='Submit application']": btn}, body="nothing here"))
    assert s._fill_easy_apply_form() and s.last_status == "Unconfirmed"

    btn = El(); s = make_li(Page({"button[aria-label='Submit application']": btn}, body=""))
    s.dry_run = True
    assert s._fill_easy_apply_form() and s.last_status == "DryRun" and not btn.clicked


def test_linkedin_validation_error_discards_and_fails():
    nxt = El()
    page = Page({"button[aria-label='Continue to next step']": nxt,
                 ".artdeco-inline-feedback--error": El(),
                 "button[aria-label='Dismiss']": El()})
    s = make_li(page)
    assert s._fill_easy_apply_form() is False and nxt.clicked


# ── BaseScraper.run orchestration ──────────────────────────────────────────
class Fake(BaseScraper):
    PLATFORM = "fake"
    def __init__(self, jobs, outcomes=None, **kw):
        super().__init__(**kw)
        self.jobs, self.outcomes = jobs, outcomes or {}
        self.order, self.closed = [], False
    def _launch_browser(self): self.order.append("launch")
    def _close_browser(self): self.closed = True
    def login(self): return True
    def search_jobs(self): return self.jobs
    def fetch_description(self, job):
        self.order.append(f"desc:{job['title']}")
        job["description"] = "We use React and CSS daily"
    def apply_to_job(self, job):
        self.order.append(f"apply:{job['title']}")
        self.last_status = self.outcomes.get(job["title"], "Applied")
        return self.last_status != "Failed"


def build(jobs, **kw):
    m = SkillMatcher(["React", "CSS"], {"role": "Frontend Developer", "skills": [], "location": "", "experience_years": 1})
    return Fake(jobs, user_data={}, matcher=m, tracker=ApplicationTracker(), headless=True,
                max_applications=kw.pop("cap", 20), dry_run=kw.pop("dry_run", False), **kw)


def job(title, n, company="Acme"):
    return {"title": title, "company": company, "url": f"https://x/{n}", "location": "", "description": "", "experience_required": 0}


def test_description_fetched_before_scoring_and_unrelated_titles_never_opened():
    s = build([job("Frontend Developer", 1), job("Sales Executive", 2)])
    r = s.run()
    assert s.order == ["launch", "desc:Frontend Developer", "apply:Frontend Developer"]
    assert r["applied"] == 1 and r["skipped"] == 1 and s.closed


def test_cap_stops_run():
    s = build([job("Frontend Developer", i, company=f"Co{i}") for i in range(5)], cap=2)
    assert s.run()["applied"] == 2


def test_unconfirmed_is_tracked_separately_and_not_counted_as_applied():
    s = build([job("Frontend Developer", 1)], outcomes={"Frontend Developer": "Unconfirmed"})
    r = s.run()
    assert r["applied"] == 0 and r["unconfirmed"] == 1
    assert s.tracker.get_all()[0]["status"] == "Unconfirmed"


def test_dry_run_records_nothing():
    s = build([job("Frontend Developer", 1)], outcomes={"Frontend Developer": "DryRun"}, dry_run=True)
    r = s.run()
    assert r["dry_run_filled"] == 1 and r["applied"] == 0 and s.tracker.get_all() == []


def test_duplicates_skipped_by_url():
    s = build([job("Frontend Developer", 1)])
    s.tracker.log("Acme", "Frontend Developer", "fake", "https://x/1")
    r = s.run()
    assert r["skipped"] == 1 and "apply:Frontend Developer" not in s.order


def test_failed_form_is_not_recorded():
    s = build([job("Frontend Developer", 1)], outcomes={"Frontend Developer": "Failed"})
    r = s.run()
    assert r["applied"] == 0 and s.tracker.get_all() == []


def test_challenge_stops_run_cleanly():
    class C(Fake):
        def fetch_description(self, job): raise ChallengeDetected("captcha")
    m = SkillMatcher([], {"role": "Frontend Developer"})
    s = C([job("Frontend Developer", 1), job("Frontend Developer", 2)], user_data={}, matcher=m,
          tracker=ApplicationTracker(), headless=True, max_applications=5, dry_run=False)
    r = s.run()
    assert r["errors"] == 1 and s.closed and not any(o.startswith("apply") for o in s.order)


def test_browser_cleanup_when_launch_fails(monkeypatch):
    import playwright.sync_api as pw
    events = []
    class Chromium:
        def launch(self, **k): raise RuntimeError("Executable doesn't exist")
    class Started:
        chromium = Chromium()
        def stop(self): events.append("stopped")
    class Ctx:
        def start(self): events.append("started"); return Started()
    monkeypatch.setattr(pw, "sync_playwright", lambda: Ctx())
    s = LinkedInScraper(user_data={}, matcher=None, tracker=None, headless=True)
    with pytest.raises(RuntimeError):
        s.run()
    assert events == ["started", "stopped"]        # driver process no longer leaked


def test_env_settings_are_honoured(monkeypatch):
    monkeypatch.setenv("HEADLESS", "false"); monkeypatch.setenv("MAX_APPLY_PER_RUN", "3"); monkeypatch.setenv("DRY_RUN", "true")
    s = LinkedInScraper(user_data={}, matcher=None, tracker=None)
    assert (s.headless, s.max_applications, s.dry_run) == (False, 3, True)


def test_cookie_loading_converts_cookie_editor_format():
    added = []
    class Ctx:
        def add_cookies(self, c): added.extend(c)
    s = LinkedInScraper(user_data={}, matcher=None, tracker=None,
                        cookies='[{"name":"li_at","value":"v","domain":".linkedin.com","expirationDate":1999999999,"sameSite":"no_restriction","hostOnly":false}]')
    s._load_cookies(Ctx())
    c = added[0]
    assert c["expires"] == 1999999999 and c["sameSite"] == "None" and c["path"] == "/" and "hostOnly" not in c
