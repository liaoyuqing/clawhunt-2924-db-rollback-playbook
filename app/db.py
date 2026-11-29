"""Database engine helpers.

Connection settings are read from the environment only; no credentials are
stored in this repository.
"""

from __future__ import annotations

import os

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Example (values from your own environment): "
            "postgresql+psycopg://USER@HOST:PORT/DBNAME"
        )
    return url


def make_engine(**kwargs) -> Engine:
    return create_engine(database_url(), pool_pre_ping=True, **kwargs)
