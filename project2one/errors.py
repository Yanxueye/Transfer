class Project2OneError(Exception):
    """Base class for expected user-facing failures."""


class BundleError(Project2OneError):
    """Raised when a bundle is invalid or unsafe."""


class ProtocolError(Project2OneError):
    """Raised when a transport frame is invalid."""


class IncompleteTransferError(Project2OneError):
    """Raised when a recording did not contain enough independent frames."""

