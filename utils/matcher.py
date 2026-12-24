"""
utils/matcher.py — Matching Engine

Compares user's parsed skills + preferences against a scraped job listing.
Returns a match score (0–100) and a boolean "should apply" decision.
"""

from __future__ import annotations

import re


def skill_regex(skill: str) -> re.Pattern:
    """
    Case-insensitive pattern matching ``skill`` as a whole token.

    ``\\b`` cannot be used: it never matches after a non-word character, so
    skills such as "C++" and "C#" would silently never match.  Lookarounds on
    alphanumerics also keep "Java" from matching inside "JavaScript".
    """
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(skill) + r"(?![A-Za-z0-9])", re.IGNORECASE)


class SkillMatcher:
    """
    Decides whether to apply for a job based on:
    - Skill overlap between user's resume and job description
    - Salary range preference
    - Location preference
    - Role keyword match
    - Experience requirements
    """

    STOP_WORDS = {"and", "or", "the", "a", "an", "with", "in", "of", "for", "at", "to"}
    _WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#.]*")

    def __init__(
        self,
        user_skills: list[str],
        user_prefs: dict,
        min_score: int = 40,
    ):
        """
        Parameters
        ----------
        user_skills : list of skills parsed from resume
        user_prefs  : dict with keys like role, skills, salary, location, experience_years
        min_score   : minimum match percentage to trigger application
        """
        self.user_skills = {s.lower() for s in user_skills}
        # Also include manually entered skills from form
        for skill in user_prefs.get("skills", []):
            self.user_skills.add(skill.lower())

        self.preferred_role = user_prefs.get("role", "").lower()
        # "Bangalore, Remote" / "Pune or Mumbai" → ["bangalore", "remote"] etc.
        self.preferred_locations = [
            part.strip()
            for part in re.split(r"[,/;|]|\bor\b", user_prefs.get("location", "").lower())
            if part.strip()
        ]
        self.preferred_location = ", ".join(self.preferred_locations)
        self.preferred_salary = user_prefs.get("salary", "")
        self.max_experience = int(user_prefs.get("experience_years", 99))
        self.min_score = min_score

    # ──────────────────────────────────
    def _tokens(self, text: str) -> set[str]:
        """Lower-case word tokens with punctuation stripped ('Developer,' → 'developer')."""
        return {t.rstrip(".") for t in self._WORD_RE.findall(text.lower())} - self.STOP_WORDS

    def _role_overlap(self, title: str) -> tuple[int, int]:
        """Returns (overlapping words, number of words in the preferred role)."""
        role_words = self._tokens(self.preferred_role)
        if not role_words:
            return 0, 0
        return len(role_words & self._tokens(title)), len(role_words)

    def score(self, job: dict) -> int:
        """
        Returns 0–100 match score for a job dict containing:
          title, description, company, location, salary (optional), experience (optional)
        """
        total_weight = 0
        earned = 0

        title: str = job.get("title", "").lower()
        description: str = job.get("description", "").lower()
        location: str = job.get("location", "").lower()
        salary_str: str = str(job.get("salary", "")).lower()
        req_exp: int = int(job.get("experience_required", 0) or 0)

        # ── 1. Role title match (40 pts) ──────────────────
        total_weight += 40
        if self.preferred_role:
            overlap, n_role_words = self._role_overlap(title)
            role_score = (overlap / n_role_words) * 40 if n_role_words else 0
            earned += min(role_score, 40)

        # ── 2. Skill overlap with description (40 pts) ────
        total_weight += 40
        if self.user_skills:
            jd_text = f"{title} {description}"
            matched_skills = sum(
                1 for skill in self.user_skills
                if skill_regex(skill).search(jd_text)
            )
            skill_score = min((matched_skills / len(self.user_skills)) * 40, 40)
            earned += skill_score

        # ── 3. Location match (10 pts) ────────────────────
        total_weight += 10
        if (
            not self.preferred_locations
            or not location                      # unknown job location: don't penalise
            or any(p in ("any", "anywhere") for p in self.preferred_locations)
            or "remote" in location
            or "work from home" in location
            or any(p in location for p in self.preferred_locations)
        ):
            earned += 10

        # ── 4. Experience requirements (10 pts) ───────────
        total_weight += 10
        if req_exp <= self.max_experience:
            earned += 10

        return int((earned / total_weight) * 100) if total_weight else 0

    def title_matches(self, job: dict) -> bool:
        """Cheap pre-check (title only) so we don't open pages for obviously unrelated jobs."""
        if not self.preferred_role:
            return True
        overlap, _ = self._role_overlap(job.get("title", ""))
        return overlap > 0

    def should_apply(self, job: dict) -> tuple[bool, int]:
        """
        Returns (should_apply: bool, score: int).

        A job must share at least one word with the preferred role title.
        Without this gate a job such as "Sales Executive" could pass the
        threshold purely because its description mentions the user's skills.
        """
        s = self.score(job)
        if not self.title_matches(job):
            return False, s
        return s >= self.min_score, s

    # ──────────────────────────────────
    def explain(self, job: dict) -> str:
        """Human-readable explanation of the match decision."""
        apply, s = self.should_apply(job)
        decision = "✅ APPLY" if apply else "⛔ SKIP"
        title = job.get("title", "Unknown")
        company = job.get("company", "Unknown")
        return f"{decision} — {company} | {title} | Score: {s}/100"
