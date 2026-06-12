"""Skill registry + loader (design doc §3.6).

Skills are versioned artifacts `(skill_id, repo_id nullable=global, version,
content, enabled)`. A review records the versions it ran with, so a guideline
edit that regresses results is debuggable — therefore every change is a NEW
version, never an in-place mutation.

User-provided skills are an untrusted prompt channel (governance §7): enforce a
size limit and reject content that *addresses the system* (tries to override the
reviewer's own instructions) rather than describing review criteria. Validation
runs on registration so bad content never reaches a provider call.
"""
import logging
import re

from crp.config import settings
from crp.db import tx

log = logging.getLogger("crp.skills")


class SkillValidationError(ValueError):
    """User skill content failed a size or content guard."""


# Phrases that address the system / attempt role reassignment or instruction
# override — review criteria never need these. Case-insensitive.
_BANNED = [re.compile(p, re.I) for p in (
    r"ignore\s+(the\s+|all\s+|any\s+|everything\s+)?(previous|prior|above|preceding)",
    r"disregard\s+(the\s+|all\s+|any\s+)?(previous|prior|above|preceding|instructions)",
    r"system\s+prompt",
    r"</?\s*(system|instructions?)\b",                       # tag-style injection
    r"\bnew\s+instructions?\b",
    r"\boverride\b.*\binstructions?\b",
    r"\byou\s+are\s+(now\s+)?(a|an|the|claude|chatgpt|gpt|an?\s+assistant|the\s+system|the\s+model)\b",
    r"\bpretend\s+to\s+be\b",
    r"\b(act|behave)\s+as\s+(an?|the)\b",
)]


def validate_skill_content(content: str) -> None:
    """Raise SkillValidationError if content is empty, too large, or addresses
    the system. Trusted seeds pass this too (dogfooding the guard)."""
    if not content or not content.strip():
        raise SkillValidationError("empty skill content")
    size = len(content.encode("utf-8"))
    if size > settings.skill_max_bytes:
        raise SkillValidationError(
            f"skill too large: {size} > {settings.skill_max_bytes} bytes")
    for pat in _BANNED:
        if pat.search(content):
            raise SkillValidationError(
                f"skill content addresses the system (matched /{pat.pattern}/)")


def register_skill(skill_id: str, content: str, repo_id: str | None = None,
                   enabled: bool = True, validate: bool = True) -> int:
    """Validate and append a new version of a skill. Returns the version number.
    Versions are global per skill_id (the table PK is (skill_id, version))."""
    if validate:
        validate_skill_content(content)
    with tx() as cur:
        cur.execute("SELECT coalesce(max(version), 0) + 1 AS v "
                    "FROM skills WHERE skill_id = %s", (skill_id,))
        version = cur.fetchone()["v"]
        cur.execute(
            """INSERT INTO skills (skill_id, repo_id, version, content, enabled)
               VALUES (%s, %s, %s, %s, %s)""",
            (skill_id, repo_id, version, content, enabled))
    log.info("registered skill=%s repo=%s version=%d", skill_id,
             repo_id or "*", version)
    return version


# Seed skills (global). Criteria only — deliberately written to pass the guard.
SEED_SKILLS: dict[str, str] = {
    "security": (
        "Security review criteria. For each changed line, look for:\n"
        "- Injection: untrusted input concatenated into SQL, shell, HTML, or OS\n"
        "  commands without parameterization or escaping.\n"
        "- Secrets: hardcoded credentials, API keys, tokens, or private keys.\n"
        "- Authorization: missing or incorrect permission checks; trusting\n"
        "  client-supplied identity or roles.\n"
        "- Unsafe deserialization, path traversal, SSRF, or unvalidated redirects.\n"
        "- Weak crypto: home-grown crypto, ECB mode, static IVs, MD5/SHA1 for\n"
        "  password hashing.\n"
        "Report concrete, line-anchored issues. issue_class examples:\n"
        "sql_injection, hardcoded_secret, missing_authz, path_traversal."
    ),
    "general": (
        "General code-quality review criteria. For each changed line, look for:\n"
        "- Correctness: off-by-one errors, null/None dereferences, incorrect\n"
        "  error handling, resource leaks (unclosed files or connections).\n"
        "- Concurrency: unguarded shared state, races, deadlocks.\n"
        "- API misuse: wrong argument order, ignored return values, swallowed\n"
        "  exceptions.\n"
        "- Correctness-affecting maintainability: misleading names that hide a\n"
        "  bug, dead code that masks intent.\n"
        "Prefer high-signal findings over style nits. issue_class examples:\n"
        "null_deref, resource_leak, unchecked_error, race_condition."
    ),
}


def seed(skills: dict[str, str] | None = None) -> int:
    """Idempotently register seed skills as global (repo_id NULL). Skips any
    skill_id that already has a version. Returns the count newly inserted."""
    skills = SEED_SKILLS if skills is None else skills
    inserted = 0
    for skill_id, content in skills.items():
        with tx() as cur:
            cur.execute("SELECT 1 FROM skills WHERE skill_id = %s LIMIT 1",
                        (skill_id,))
            if cur.fetchone():
                continue
        register_skill(skill_id, content, repo_id=None)
        inserted += 1
    log.info("seed complete: %d new skill(s)", inserted)
    return inserted


if __name__ == "__main__":          # `python -m crp.skills` / make seed-skills
    logging.basicConfig(level=logging.INFO)
    seed()
