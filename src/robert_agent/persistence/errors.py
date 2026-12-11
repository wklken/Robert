"""Preserve the database failures that application code already distinguishes."""

from contextlib import contextmanager
from sqlite3 import DatabaseError as DatabaseError
from sqlite3 import Error as Error
from sqlite3 import IntegrityError as IntegrityError
from sqlite3 import OperationalError as OperationalError
from sqlite3 import ProgrammingError as ProgrammingError

from sqlalchemy.exc import DBAPIError, ResourceClosedError


@contextmanager
def translate_driver_errors():
    try:
        yield
    except DBAPIError as error:
        # Report the underlying failure without SQLAlchemy's statement and bindings.
        raise error.orig from None
    except ResourceClosedError:
        raise ProgrammingError("Cannot operate on a closed database.") from None


def database_busy(error):
    """Recognize SQLite lock contention, including extended result codes."""
    name = getattr(error, "sqlite_errorname", None)
    if name:
        return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
    message = str(error)
    return message in {
        "database is locked",
        "database table is locked",
        "database schema is locked",
    } or message.startswith(("database table is locked:", "database schema is locked:"))
