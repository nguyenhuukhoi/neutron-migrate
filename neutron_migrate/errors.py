"""Exit codes and tool exceptions (DESIGN-V2 §10, shared by net-sync)."""

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_APPLY_INCOMPLETE = 4
EXIT_ROLLBACK_INCOMPLETE = 5


class ToolError(Exception):
    """Base class: an error with a well-defined exit code."""

    exit_code = EXIT_UNEXPECTED


class UsageError(ToolError):
    """Bad arguments, rc file missing variables, bad journal schema."""

    exit_code = EXIT_USAGE


class PreflightFailed(ToolError):
    """Preflight found ERROR findings; nothing was changed."""

    exit_code = EXIT_PREFLIGHT


class ApplyIncomplete(ToolError):
    exit_code = EXIT_APPLY_INCOMPLETE


class RollbackIncomplete(ToolError):
    exit_code = EXIT_ROLLBACK_INCOMPLETE
