import httpx


class LarexActionError(Exception):
    """Base exception raised by the LAREX Action SDK."""


class ActionCancelled(LarexActionError):
    """Raised when LAREX asks the processor to stop cooperatively."""


class ActionUrlSecurityError(LarexActionError):
    """Raised when a LAREX callback or download URL violates the SDK URL policy."""


class IncrementalResultsUnsupported(LarexActionError):
    """Raised when a processor requests incremental results from an older LAREX server."""


class CustomFileResultsUnsupported(LarexActionError):
    """Raised when a processor returns custom files to an older LAREX server."""


class EvaluationReportsUnsupported(LarexActionError):
    """Raised when a processor returns a structured report to an older LAREX server."""


class ResultSubmissionError(httpx.HTTPStatusError, LarexActionError):
    """Raised when LAREX rejects a result callback with a non-success response."""


class RunReportsUnsupported(LarexActionError):
    """The server cannot retain structured outcomes and run reports."""


class PageResultRejected(ResultSubmissionError):
    """LAREX durably recorded invalid page output; processing can continue."""
