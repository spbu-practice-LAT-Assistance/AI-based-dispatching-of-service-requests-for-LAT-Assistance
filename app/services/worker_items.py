"""Recoverable item failures for database-backed pollers."""

from sqlalchemy.exc import DBAPIError


def is_local_database_failure(exc: DBAPIError) -> bool:
    """Identify item SQL errors after the transaction has rolled back."""
    sqlstate = getattr(exc.orig, "sqlstate", "") or ""
    return not exc.connection_invalidated and (
        sqlstate.startswith(("22", "23")) or sqlstate in {"40001", "40P01", "55P03"}
    )
