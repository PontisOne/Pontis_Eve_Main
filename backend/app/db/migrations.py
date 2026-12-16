"""Apply ``backend/migrations/*.sql`` at startup: each file once, in filename order.

The server runs this right after its own schema setup, before it accepts
requests, so a deploy always has the schema its code needs. Nothing has to be
registered anywhere: a migration is a new ``.sql`` file whose name sorts after
the existing ones (they start with the date, ``YYYYMMDD_``).

* Each applied file is recorded in ``schema_migrations`` (name and checksum)
  and never runs again. A database from before this table existed re-runs
  every file once; they are all written to be safe to repeat
  (``IF NOT EXISTS``, ``DROP ... IF EXISTS`` before ``ADD``).
* An advisory lock makes copies of the app that start together take turns,
  so a file never runs twice at once.
* A file runs as written, in one round trip: without its own ``BEGIN`` and
  ``COMMIT`` the whole file is one transaction and an error undoes all of it.
* If a file fails, startup fails with the file named in the error, and the
  server does not start on a schema it does not match.
* ``MIGRATIONS_ON_STARTUP=false`` skips this (for example to run a slow
  migration by hand first).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
# Any fixed number; every copy of the app must use the same one.
ADVISORY_LOCK_KEY = 7_331_204_118
# How long one statement may wait for a table lock held by the running app.
LOCK_TIMEOUT = "60s"
CONNECT_TIMEOUT_SECONDS = 30

CREATE_TRACKING_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT PRIMARY KEY,
    checksum   TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


class MigrationError(RuntimeError):
    """A migration file failed; the message names the file."""


@dataclass
class MigrationResult:
    applied: list[str] = field(default_factory=list)
    already_applied: int = 0
    # Files edited after they were applied. They are not run again: a fix to
    # an applied migration belongs in a new file.
    changed: list[str] = field(default_factory=list)


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(directory.glob("*.sql"), key=lambda path: path.name)


def checksum(sql: str) -> str:
    # Line endings depend on the checkout, not the migration.
    return hashlib.sha256(sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def asyncpg_dsn(database_url: str) -> str:
    """The app's SQLAlchemy URL in the form asyncpg accepts."""
    return re.sub(r"^postgres(?:ql)?(?:\+\w+)?://", "postgresql://", database_url)


def startup_migrations_enabled() -> bool:
    value = os.environ.get("MIGRATIONS_ON_STARTUP", "true").strip().lower()
    return value not in {"0", "false", "no", "off"}


async def apply_pending(connection: Any, files: list[Path]) -> MigrationResult:
    """Run every file not yet recorded, in order, on an asyncpg connection."""
    result = MigrationResult()
    # Wait as long as needed for another copy of the app to finish.
    await connection.fetchval("SELECT pg_advisory_lock($1)", ADVISORY_LOCK_KEY)
    try:
        await connection.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        await connection.execute(CREATE_TRACKING_TABLE)
        rows = await connection.fetch(
            "SELECT filename, checksum FROM schema_migrations"
        )
        recorded = {row["filename"]: row["checksum"] for row in rows}
        for path in files:
            sql = path.read_text(encoding="utf-8")
            digest = checksum(sql)
            if path.name in recorded:
                result.already_applied += 1
                if recorded[path.name] != digest:
                    result.changed.append(path.name)
                continue
            logger.info("[migrations] applying %s", path.name)
            try:
                await connection.execute(sql)
            except Exception as error:
                if connection.is_in_transaction():
                    # A file with its own BEGIN failed inside it.
                    await connection.execute("ROLLBACK")
                raise MigrationError(
                    f"migration {path.name} failed: {error}"
                ) from error
            await connection.execute(
                "INSERT INTO schema_migrations (filename, checksum) VALUES ($1, $2) "
                "ON CONFLICT (filename) DO NOTHING",
                path.name,
                digest,
            )
            result.applied.append(path.name)
    finally:
        await connection.execute("RESET lock_timeout")
        await connection.fetchval("SELECT pg_advisory_unlock($1)", ADVISORY_LOCK_KEY)
    return result


async def run_startup_migrations(
    database_url: str, directory: Path = MIGRATIONS_DIR
) -> MigrationResult | None:
    """Bring the database up to date before the server takes requests."""
    if not startup_migrations_enabled():
        logger.warning("[migrations] skipped: MIGRATIONS_ON_STARTUP is off")
        return None
    import asyncpg

    connection = await asyncpg.connect(
        asyncpg_dsn(database_url), timeout=CONNECT_TIMEOUT_SECONDS
    )
    try:
        result = await apply_pending(connection, migration_files(directory))
    finally:
        await connection.close()
    logger.info(
        "[migrations] up to date: applied=%d already_applied=%d%s",
        len(result.applied),
        result.already_applied,
        f" ({', '.join(result.applied)})" if result.applied else "",
    )
    for name in result.changed:
        logger.warning(
            "[migrations] %s was edited after it was applied; it is not run again. "
            "Put schema changes in a new migration file.",
            name,
        )
    return result
