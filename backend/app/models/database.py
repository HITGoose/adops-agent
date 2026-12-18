import os
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine


@lru_cache
def mysql_engine() -> Engine:
    url = URL.create(
        "mysql+pymysql",
        username=os.environ["MYSQL_USER"],
        password=os.environ["MYSQL_PASSWORD"],
        host="mysql",
        database=os.environ["MYSQL_DATABASE"],
        query={"charset": "utf8mb4"},
    )
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)


@lru_cache
def pgvector_engine() -> Engine:
    url = URL.create(
        "postgresql+psycopg",
        username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host="pgvector",
        database=os.environ["POSTGRES_DB"],
    )
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)
