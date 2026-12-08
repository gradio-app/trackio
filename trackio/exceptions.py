class TrackioAPIError(Exception):
    pass


class TrackioUnavailableError(Exception):
    """The server could not complete the request right now; retrying it later
    is safe and expected."""


class IncompatibleServerError(RuntimeError):
    pass
