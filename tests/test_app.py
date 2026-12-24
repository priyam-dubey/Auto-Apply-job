import io
import json
import os
import stat
import time

import pytest

PDF = (io.BytesIO(b"%PDF-1.4\n%fake"), "my resume.pdf")


@pytest.fixture
def appmod(monkeypatch):
    import importlib
    import app as A
    importlib.reload(A)          # fresh registry/tracker in this test's cwd

    class FakeScraper:
        instances = []
        def __init__(self, **kw):
            self.kw = kw
            FakeScraper.instances.append(self)
        def run(self):
            self.kw["log_fn"]("[fake] running")
            return {"applied": 2, "unconfirmed": 1, "skipped": 0, "errors": 0, "dry_run_filled": 0}
    monkeypatch.setattr(A, "SCRAPERS", {"linkedin": FakeScraper, "internshala": FakeScraper, "unstop": FakeScraper})
    A.FakeScraper = FakeScraper
    FakeScraper.instances.clear()
    return A


def wait_done(c, jid):
    for _ in range(100):
        j = c.get(f"/api/job/{jid}").get_json()
        if j["status"] in ("done", "error"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def form(**over):
    d = {"name": "T U", "phone": "+911234567890", "role": "Frontend Developer", "skills": "React,CSS",
         "location": "Bangalore", "experience": "1", "platforms": ["linkedin"],
         "linkedin_url": "https://linkedin.com/in/x", "portfolio_url": "https://github.com/x",
         "resume": (io.BytesIO(b"%PDF-1.4\n%fake"), "my resume.pdf")}
    d.update(over)
    return d


def test_dotenv_is_loaded(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("MAX_APPLY_PER_RUN=7\nHEADLESS=false\n")
    monkeypatch.delenv("MAX_APPLY_PER_RUN", raising=False)
    import importlib, app as A
    importlib.reload(A)
    assert os.environ["MAX_APPLY_PER_RUN"] == "7"
    assert A.env_int("MAX_APPLY_PER_RUN", 20) == 7


def test_submit_persists_all_profile_fields_with_private_permissions(appmod):
    c = appmod.app.test_client()
    r = c.post("/api/submit", data=form(linkedin_cookies='[{"name":"li_at","value":"SECRETVALUE"}]'),
               content_type="multipart/form-data")
    assert r.status_code == 200
    wait_done(c, r.get_json()["job_id"])
    saved = json.load(open("user_data.json"))
    assert saved["phone"] == "+911234567890" and saved["name"] == "T U"
    assert saved["linkedin_url"] and saved["portfolio_url"]
    assert "SECRETVALUE" not in open("user_data.json").read()            # cookies encrypted at rest
    assert stat.S_IMODE(os.stat("user_data.json").st_mode) == 0o600
    # scraper got decrypted cookies, the dry-run flag and the cap
    kw = appmod.FakeScraper.instances[0].kw
    assert "SECRETVALUE" in kw["cookies"] and kw["dry_run"] is False and kw["max_applications"] == 20


def test_resume_filename_is_sanitised_and_validated(appmod):
    c = appmod.app.test_client()
    r = c.post("/api/submit", data=form(resume=(io.BytesIO(b"%PDF-1.4"), "../../evil name.pdf")),
               content_type="multipart/form-data")
    assert r.status_code == 200
    wait_done(c, r.get_json()["job_id"])
    names = os.listdir("resumes")
    assert len(names) == 1 and "/" not in names[0] and ".." not in names[0]
    bad = c.post("/api/submit", data=form(resume=(io.BytesIO(b"MZ not a pdf"), "x.pdf")),
                 content_type="multipart/form-data")
    assert bad.status_code == 400
    bad = c.post("/api/submit", data=form(resume=(io.BytesIO(b"%PDF-1.4"), "x.exe")),
                 content_type="multipart/form-data")
    assert bad.status_code == 400


def test_validation_errors(appmod):
    c = appmod.app.test_client()
    post = lambda **o: c.post("/api/submit", data=form(**o), content_type="multipart/form-data")
    assert post(role="").status_code == 400
    assert post(platforms=["myspace"]).status_code == 400
    assert post(linkedin_cookies="not json").status_code == 400


def test_dry_run_flag_and_cap_shared_across_platforms(appmod, monkeypatch):
    monkeypatch.setenv("MAX_APPLY_PER_RUN", "3")
    c = appmod.app.test_client()
    r = c.post("/api/submit", data=form(platforms=["linkedin", "internshala", "unstop"], dry_run="on"),
               content_type="multipart/form-data")
    assert r.get_json()["dry_run"] is True
    j = wait_done(c, r.get_json()["job_id"])
    insts = appmod.FakeScraper.instances
    assert len(insts) == 1                      # fake used 3 of cap 3 -> remaining platforms skipped
    assert insts[0].kw["dry_run"] is True and insts[0].kw["max_applications"] == 3
    assert any("cap reached" in l for l in j["log"])


def test_second_run_rejected_while_active(appmod, monkeypatch):
    import threading
    gate = threading.Event()
    class Slow(appmod.FakeScraper):
        def run(self):
            gate.wait(5)
            return {}
    monkeypatch.setattr(appmod, "SCRAPERS", {"linkedin": Slow})
    c = appmod.app.test_client()
    r1 = c.post("/api/submit", data=form(), content_type="multipart/form-data")
    r2 = c.post("/api/submit", data=form(), content_type="multipart/form-data")
    assert r1.status_code == 200 and r2.status_code == 409
    gate.set()
    wait_done(c, r1.get_json()["job_id"])
    assert c.post("/api/submit", data=form(), content_type="multipart/form-data").status_code == 200


def test_worker_crash_marks_job_error_not_stuck_running(appmod, monkeypatch):
    monkeypatch.setattr(appmod, "parse_resume", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    c = appmod.app.test_client()
    r = c.post("/api/submit", data=form(), content_type="multipart/form-data")
    j = wait_done(c, r.get_json()["job_id"])
    assert j["status"] == "error" and any("boom" in l for l in j["log"])


def test_cross_origin_post_rejected(appmod):
    c = appmod.app.test_client()
    r = c.post("/api/submit", data=form(), content_type="multipart/form-data",
               headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_patch_validation(appmod):
    c = appmod.app.test_client()
    i = appmod.tracker.log("Acme", "Dev", "linkedin")
    assert c.patch(f"/api/applications/{i}", data="[1]", content_type="application/json").status_code == 400
    assert c.patch(f"/api/applications/{i}", json={"status": "<script>"}).status_code == 400
    assert c.patch("/api/applications/9999", json={"status": "Interview"}).status_code == 404
    assert c.patch(f"/api/applications/{i}", json={"status": "Interview"}).status_code == 200


def test_status_endpoint_never_exposes_key(appmod, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-SUPERSECRET")
    body = appmod.app.test_client().get("/api/status").get_data(as_text=True)
    assert "SUPERSECRET" not in body and '"ai_enabled":true' in body.replace(" ", "")
