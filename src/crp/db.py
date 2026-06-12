"""Postgres access. psycopg3 pool; tx() yields a cursor inside a transaction
so business writes and outbox emission are atomic (outbox pattern)."""
from contextlib import contextmanager

import psycopg
from psycopg_pool import ConnectionPool

from crp.config import settings

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(settings.database_url, min_size=1, max_size=10,
                               kwargs={"autocommit": False}, open=True)
    return _pool


@contextmanager
def tx():
    with pool().connection() as conn:
        with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
            yield cur
        # context manager commits on success / rolls back on exception
