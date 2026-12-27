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
