"""Error type of progon-server and the mapping of error codes to exit codes (protocol §3)."""

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CREDENTIAL = 3
EXIT_STATE = 4
EXIT_RETRYABLE = 10
EXIT_INFRASTRUCTURE = 12

# Every error code the server emits, with its exit class. A code missing here is a
# programming error and is reported as infrastructure.
EXIT_CODES = {
    # usage: the request itself is malformed
    "invalid_arguments": EXIT_USAGE,
    "invalid_spec": EXIT_USAGE,
    "unsafe_archive": EXIT_USAGE,
    "secret_too_large": EXIT_USAGE,
    # credential or ownership
    "invalid_credential": EXIT_CREDENTIAL,
    "unknown_grant": EXIT_CREDENTIAL,
    "ownership_mismatch": EXIT_CREDENTIAL,
    "unsafe_path": EXIT_CREDENTIAL,
    # state
    "client_outdated": EXIT_STATE,
    "idempotency_conflict": EXIT_STATE,
    "drain_owned": EXIT_STATE,
    "grant_expired": EXIT_STATE,
    "grant_released": EXIT_STATE,
    "grant_started": EXIT_STATE,
    "not_started": EXIT_STATE,
    "image_missing": EXIT_STATE,
    "upload_too_large": EXIT_STATE,
    "upload_required": EXIT_STATE,
    "source_store_disabled": EXIT_STATE,
    "source_missing": EXIT_STATE,
    "source_mismatch": EXIT_STATE,
    "source_stale": EXIT_STATE,
    "buildkit_unavailable": EXIT_STATE,
    # the image stage of a project image (protocol §3 `image-build`)
    "image_build_invalid": EXIT_USAGE,
    "image_base_not_found": EXIT_STATE,
    "image_build_failed": EXIT_STATE,
    "image_build_timeout": EXIT_STATE,
    "image_grant_closed": EXIT_STATE,
    "image_unusable": EXIT_STATE,
    "image_registry_unavailable": EXIT_RETRYABLE,
    "image_builder_unavailable": EXIT_RETRYABLE,
    "image_insufficient_disk": EXIT_RETRYABLE,
    "image_disk_full": EXIT_RETRYABLE,
    # capacity or pending work: the client may retry
    "insufficient_capacity": EXIT_RETRYABLE,
    "image_stage_running": EXIT_RETRYABLE,
    "budget_exceeded": EXIT_RETRYABLE,
    "cleanup_pending": EXIT_RETRYABLE,
    "preparation_pending": EXIT_RETRYABLE,
    "draining": EXIT_RETRYABLE,
    # infrastructure
    "config_invalid": EXIT_INFRASTRUCTURE,
    "docker_unavailable": EXIT_INFRASTRUCTURE,
    "docker_error": EXIT_INFRASTRUCTURE,
    "broker_failed": EXIT_INFRASTRUCTURE,
    "reclaim_failed": EXIT_INFRASTRUCTURE,
    "buildkit_failed": EXIT_INFRASTRUCTURE,
    "state_corrupt": EXIT_INFRASTRUCTURE,
    "report_unrecorded": EXIT_INFRASTRUCTURE,
    "remove_failed": EXIT_INFRASTRUCTURE,
    "source_store_unavailable": EXIT_INFRASTRUCTURE,
    "upload_timeout": EXIT_INFRASTRUCTURE,
    "internal_error": EXIT_INFRASTRUCTURE,
}


class ProgonError(Exception):
    """A refusal or failure reported to the client as `{"ok": false, "error": {...}}`."""

    def __init__(self, code, message, details=None, exit_code=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})
        self._exit_code = exit_code

    @property
    def exit_code(self):
        if self._exit_code is not None:
            return self._exit_code
        return EXIT_CODES.get(self.code, EXIT_INFRASTRUCTURE)

    def to_json(self):
        return {"ok": False, "error": {"code": self.code, "message": self.message, "details": self.details}}


def from_component(exc):
    """A ProgonError for an error of the broker or image preparation components, else None.

    Those components raise their own error type with the same fields (code, message,
    exit_code, details) and the same exit classes.
    """
    if isinstance(exc, ProgonError):
        return exc
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    exit_code = getattr(exc, "exit_code", None)
    if isinstance(code, str) and isinstance(message, str) and exit_code in (
            EXIT_USAGE, EXIT_CREDENTIAL, EXIT_STATE, EXIT_RETRYABLE, EXIT_INFRASTRUCTURE):
        details = getattr(exc, "details", None)
        return ProgonError(code, message, details if isinstance(details, dict) else None, exit_code)
    return None
