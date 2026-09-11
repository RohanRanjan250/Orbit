import pathlib
import time

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=10,
                               kwargs={"row_factory": dict_row, "autocommit": False}, open=True)
    return _pool


def migrate(retries: int = 30) -> None:
    sql = (pathlib.Path(__file__).parent / "schema.sql").read_text()
    for i in range(retries):
        try:
            with pool().connection() as conn:
                # Serialise concurrent migrations from api + worker starting together.
                conn.execute("SELECT pg_advisory_xact_lock(424242)")
                conn.execute(sql)
            return
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(1)
