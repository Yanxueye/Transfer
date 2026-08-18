class RepoBeamError(Exception):
    """An expected, user-facing RepoBeam failure."""


class GitError(RepoBeamError):
    """A Git command failed or the repository cannot be bundled safely."""


class SessionError(RepoBeamError):
    """Received optical-transfer chunks are missing, unsafe, or corrupt."""

