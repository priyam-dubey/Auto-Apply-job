import utils.resume_parser as rp
from utils import ai_client
from utils.matcher import SkillMatcher, skill_regex


def make(role="Frontend Developer", location="Bangalore, Remote", skills=("React", "CSS")):
    return SkillMatcher(list(skills), {"role": role, "skills": [], "location": location, "experience_years": 0})


def test_unrelated_title_is_rejected_even_if_description_matches_skills():
    ok, _ = make().should_apply({"title": "Sales Executive", "location": "Bangalore", "description": "React CSS"})
    assert ok is False


def test_title_with_punctuation_matches():
    ok, _ = make().should_apply({"title": "Frontend Developer, Remote", "location": "", "description": ""})
    assert ok is True


def test_location_list_and_remote():
    m = make()
    base = {"title": "Frontend Developer", "description": "React"}
    assert m.score({**base, "location": "Bangalore"}) == m.score({**base, "location": "Remote"})
    assert m.score({**base, "location": "Delhi"}) < m.score({**base, "location": "Bangalore"})
    assert m.score({**base, "location": "Pune, Bangalore"}) == m.score({**base, "location": "Bangalore"})


def test_cpp_and_csharp_are_matched():
    assert skill_regex("C++").search("We need C++, and C#.")
    assert skill_regex("C#").search("We need C++, and C#.")
    assert not skill_regex("Java").search("JavaScript developer")
    assert not skill_regex("Go").search("Google")
    found = rp._match_skills_from_text("Skills: C++, C#, Python, JavaScript")
    assert {"C++", "C#", "Python", "JavaScript"} <= set(found) and "Java" not in found


def test_clean_ai_skills_rejects_junk():
    out = rp._clean_ai_skills("Python, - React\n* Docker; " + "x" * 50 + ", https://evil.example")
    assert out == ["Python", "React", "Docker"]
    assert len(rp._clean_ai_skills(",".join(f"s{i}" for i in range(100)))) == rp.MAX_AI_SKILLS


def test_ai_extraction_disabled_without_key(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("AI must not be called without a key")
    monkeypatch.setattr(ai_client, "generate_text", boom)
    assert rp._ai_extract_skills("resume text") == []


def test_ai_extraction_uses_gemini_and_caches(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    calls = []
    monkeypatch.setattr(ai_client, "generate_text",
                        lambda prompt, **kw: calls.append(prompt) or "Python, Kubernetes")
    logs = []
    assert rp._ai_extract_skills("My resume", logs.append) == ["Python", "Kubernetes"]
    assert rp._ai_extract_skills("My resume", logs.append) == ["Python", "Kubernetes"]
    assert len(calls) == 1                                  # second call served from cache
    assert any("cached" in l for l in logs)
    assert "<resume>" in calls[0]                           # untrusted text is delimited


def test_ai_failure_degrades_gracefully(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    def fail(*a, **k):
        raise ai_client.AIQuotaError("Gemini free-tier quota or rate limit reached")
    monkeypatch.setattr(ai_client, "generate_text", fail)
    logs = []
    assert rp._ai_extract_skills("resume", logs.append) == []
    assert logs and "skipped" in logs[0]


def test_parse_resume_missing_file_returns_empty():
    assert rp.parse_resume("") == [] and rp.parse_resume("nope.pdf") == []
