"""Integration-test isolation.

claim() is intentionally global per topic (that's the production semantic),
so any unacked message from a previous run leaks into the next. Each
integration test therefore starts from truncated tables. These tests must
only ever point at a disposable dev database.
"""
import pytest

try:
    import psycopg
    from crp.config import settings
    psycopg.connect(settings.database_url, connect_timeout=2).close()
    _DB = True
except Exception:
    _DB = False


@pytest.fixture(autouse=True)
def clean_tables():
    if not _DB:
        yield
        return
    from crp.db import tx
    with tx() as cur:
        cur.execute("TRUNCATE outbox, mr_reviews, findings, dlq, skills, "
                    "mr_summaries, finding_feedback RESTART IDENTITY")
    yield
