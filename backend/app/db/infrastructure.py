"""Authoritative SQLAlchemy engine and async session factory."""

from __future__ import annotations

import os

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import DATABASE_URL

# Connections shared by everyone using the app. The default (5, plus 10
# overflow) made people queue for a connection once a handful were active.
DB_POOL_SIZE = max(1, int(os.environ.get("DB_POOL_SIZE", "20")))
DB_MAX_OVERFLOW = max(0, int(os.environ.get("DB_MAX_OVERFLOW", "20")))

engine = create_async_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=DB_POOL_SIZE,
    max_overflow=DB_MAX_OVERFLOW,
    pool_timeout=30,
)
SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False)
