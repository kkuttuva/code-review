"""Apply migrations/*.sql in filename order, recorded in schema_migrations."""
import pathlib
import sys

import psycopg

from crp.config import settings

MIGRATIONS = pathlib.Path(__file__).resolve().parents[2] / "migrations"


def main() -> int:
    with psycopg.connect(settings.database_url) as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS schema_migrations
                       (filename TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        cur.execute("SELECT filename FROM schema_migrations")
        done = {r[0] for r in cur.fetchall()}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            print(f"applying {f.name}")
            cur.execute(f.read_text())
            cur.execute("INSERT INTO schema_migrations (filename) VALUES (%s)",
                        (f.name,))
        conn.commit()
    print("migrations up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
