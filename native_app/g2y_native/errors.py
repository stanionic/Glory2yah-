"""Exceptions shared by the native offline-first client."""


class NativeError(Exception):
    """Base class for every recoverable native-client error."""


class OfflineError(NativeError):
    """The device/server is unreachable and no usable cached data exists."""


class LiveConnectionRequired(NativeError):
    """The action needs a live connection and must never be queued offline.

    Login/OTP, payments, renewals, transfers, withdrawals, checkout and any
    route that is not explicitly allow-listed raise this error.
    """


class AuthRequired(NativeError):
    """The server rejected the stored session (or none exists)."""


class AuthError(AuthRequired):
    """Login was refused (bad identifier/password or unverified session)."""


class ApiError(NativeError):
    """The server answered with an HTTP/application error."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload
