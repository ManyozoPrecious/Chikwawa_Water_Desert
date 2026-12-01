"""Database access: one small connection pool shared by all endpoints."""
import os
from contextlib import contextmanager

from psycopg2.extras import RealDictCursor
from psycopg2.pool import SimpleConnectionPool

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/chikwawa_water",
)

_pool = None


def init_pool():
    global _pool
    _pool = SimpleConnectionPool(1, 8, dsn=DATABASE_URL)


def close_pool():
    global _pool
    if _pool is not None:
        _pool.closeall()
        _pool = None


@contextmanager
def _cursor():
    conn = _pool.getconn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _pool.putconn(conn)


def query_all(sql, params=None):
    with _cursor() as cur:
        cur.execute(sql, params or {})
        return cur.fetchall()


def query_one(sql, params=None):
    with _cursor() as cur:
        cur.execute(sql, params or {})
        return cur.fetchone()
