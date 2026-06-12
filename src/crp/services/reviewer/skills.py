"""Applicable-skills provider (seam for T8's registry/loader).

A subagent runs per applicable skill: enabled global skills (repo_id IS NULL)
plus repo-specific ones, latest version per skill_id. Returns [] until T8 seeds
the table. Injectable into the worker so review orchestration is testable with
fakes and no database.
"""
from dataclasses import dataclass

from crp.db import tx


@dataclass(frozen=True)
class Skill:
    skill_id: str
    version: int
    content: str


def db_skills_provider(repo_id: str) -> list[Skill]:
    """Enabled global + repo skills, one row (latest version) per skill_id."""
    with tx() as cur:
        cur.execute(
            """SELECT DISTINCT ON (skill_id) skill_id, version, content
               FROM skills
               WHERE enabled AND (repo_id IS NULL OR repo_id = %s)
               ORDER BY skill_id, version DESC""",
            (repo_id,),
        )
        rows = cur.fetchall()
    return [Skill(r["skill_id"], r["version"], r["content"]) for r in rows]
