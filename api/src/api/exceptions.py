class ApiException(Exception):
    """Base class for all API exceptions."""

    def __init__(self, message: str, status_code: int, *args: object) -> None:
        super().__init__(*args)
        self.message = message
        self.status_code = status_code


class ValidationException(ApiException):
    status_code = 400

    def __init__(self, message: str, *args: object) -> None:
        super().__init__(message, self.status_code, *args)


class UnresolvableDependencyException(ApiException):
    status_code = 422

    def __init__(self, message: str, *args: object) -> None:
        super().__init__(message, self.status_code, *args)


class ChannelNotFoundException(ApiException):
    status_code = 404

    def __init__(self, message: str, *args: object) -> None:
        super().__init__(message, self.status_code, *args)
