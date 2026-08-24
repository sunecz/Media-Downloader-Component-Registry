class AdminError(Exception):
    """Base class for all admin errors. Carries an exit code."""
    exit_code: int

    def __init__(self, message: str) -> None:
        super().__init__(message)


class ProtocolError(AdminError):
    """Raised when the framed protocol stream from stdin is malformed."""
    exit_code = 10


class ValidationError(AdminError):
    """Raised when input data fails validation (bad name, version, path, etc.)."""
    exit_code = 11


class StorageError(AdminError):
    """Raised when a filesystem operation fails during artifact staging."""
    exit_code = 12


class DatabaseError(AdminError):
    """Raised when a database operation fails during ingest."""
    exit_code = 13


class NotFoundError(AdminError):
    """Raised when no row matches the given id or natural key."""
    exit_code = 14


class AmbiguousError(AdminError):
    """Raised when a natural-key target lookup matches more than one row."""
    exit_code = 15
