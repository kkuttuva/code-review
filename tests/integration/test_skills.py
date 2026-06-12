"""Skill registry integration tests — require Postgres.
Run via: make db-up && make migrate && pytest tests/integration -q
"""
import pytest

pytestmark = pytest.mark.integration

try:
    import psycopg
    from crp.config import settings
    psycopg.connect(settings.database_url, connect_timeout=2).close()
    DB = True
except Exception:
    DB = False

if not DB:
    pytest.skip("no database available", allow_module_level=True)

from crp.services.reviewer.skills import db_skills_provider
from crp.skills import SEED_SKILLS, register_skill, seed


def test_seed_is_idempotent():
    assert seed() == len(SEED_SKILLS)        # first run inserts both
    assert seed() == 0                       # second run is a no-op


def test_register_appends_versions():
    assert register_skill("custom", "criteria v1", repo_id="org/repo") == 1
    assert register_skill("custom", "criteria v2", repo_id="org/repo") == 2


def test_provider_returns_latest_seeded_globals():
    seed()
    register_skill("security", "criteria v2 (override)", repo_id=None)  # bump
    skills = {s.skill_id: s for s in db_skills_provider("org/repo")}
    assert set(skills) >= set(SEED_SKILLS)            # global seeds visible
    assert skills["security"].version == 2           # latest version wins


def test_provider_scopes_repo_skills():
    register_skill("repo_only", "criteria", repo_id="org/a")
    assert "repo_only" in {s.skill_id for s in db_skills_provider("org/a")}
    assert "repo_only" not in {s.skill_id for s in db_skills_provider("org/b")}
