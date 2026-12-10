class TrackioAPIError(Exception):
    pass


class TrackioUnavailableError(Exception):
    pass


class IncompatibleServerError(RuntimeError):
    pass
