"""Domain exceptions for PyShare."""


class PyShareError(Exception):
    """Base exception for all PyShare errors."""


class ConfigError(PyShareError):
    """Invalid configuration or home directory error."""


class ProjectNotFoundError(PyShareError):
    """Raised when a project cannot be located or is not registered."""


class ProjectExistsError(PyShareError):
    """Raised when attempting to create a project that already exists."""


class WheelError(PyShareError):
    """Raised when a wheel file is invalid or corrupt."""


class UnsupportedWheelLayoutError(WheelError):
    """Raised when a wheel uses a layout unsupported by PyShare."""


class BuildError(PyShareError):
    """Raised when building a source distribution or local package fails."""


class SdistError(BuildError):
    """Raised when a source distribution archive or build-system declaration is invalid."""


class BuildBackendError(BuildError):
    """Raised when a PEP 517 backend hook fails or returns an invalid result."""

    def __init__(
        self,
        message: str,
        *,
        hook: str | None = None,
        error_type: str | None = None,
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
        backend_traceback: str = "",
    ) -> None:
        super().__init__(message)
        self.hook = hook
        self.error_type = error_type
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.backend_traceback = backend_traceback


class BuildTimeoutError(BuildError):
    """Raised when a PEP 517 backend subprocess exceeds its execution timeout."""

    def __init__(
        self,
        message: str,
        *,
        hook: str | None = None,
        timeout_seconds: float | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.hook = hook
        self.timeout_seconds = timeout_seconds
        self.stdout = stdout
        self.stderr = stderr


class CompatibilityError(PyShareError):
    """Raised when no compatible wheel or store package matches the project ABI/platform."""


class DependencyResolutionError(PyShareError):
    """Raised when dependency resolution fails or encounters version conflicts."""


class LinkError(PyShareError):
    """Raised when symlinking or unlinking package files fails."""


class StoreError(PyShareError):
    """Raised on central store operation errors."""


class IntegrityError(PyShareError):
    """Raised when store or environment integrity verification fails."""


class LockTimeoutError(PyShareError):
    """Raised when acquiring a PyShare lock exceeds the configured timeout."""


class TransactionError(PyShareError):
    """Raised when a transactional boundary or rollback fails."""


class RecoveryError(PyShareError):
    """Raised when crash recovery encounters unrecoverable state."""


class LockfileError(PyShareError):
    """Raised when a project lockfile is invalid, corrupt, or inconsistent."""
