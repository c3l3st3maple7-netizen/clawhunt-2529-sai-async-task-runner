"""Print the versions of everything the gate depends on (CI log evidence)."""

from __future__ import annotations

import os
import sys

import psycopg
import redis
from sqlalchemy.engine import make_url


def main() -> int:
    url = make_url(os.environ["DATABASE_URL"])
    print("python:", sys.version.split()[0])
    with psycopg.connect(
        host="127.0.0.1",
        port=url.port or 5432,
        user=url.username,
        password=url.password,
        dbname=url.database,
    ) as conn:
        row = conn.execute("select version()").fetchone()
        print("postgres:", row[0] if row else "unknown")
    client = redis.Redis.from_url(os.environ["REDIS_URL"])
    print("redis:", client.info("server")["redis_version"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
