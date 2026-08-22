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
