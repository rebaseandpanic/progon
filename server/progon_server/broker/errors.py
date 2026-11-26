"""The error type of the broker and of image preparation.

`code` is the stable machine code, `exit_code` follows the server protocol
(2 usage, 3 credential/ownership, 4 state, 10 capacity/pending, 12 infrastructure),
`http_status` is what the broker answers on its Docker socket.
"""

EXIT_USAGE = 2
EXIT_OWNERSHIP = 3
EXIT_STATE = 4
EXIT_CAPACITY = 10
EXIT_INFRASTRUCTURE = 12

_HTTP_BY_EXIT = {
    EXIT_USAGE: 400,
    EXIT_OWNERSHIP: 403,
    EXIT_STATE: 409,
    EXIT_CAPACITY: 409,
    EXIT_INFRASTRUCTURE: 503,
}


class BrokerError(Exception):
    def __init__(self, code, message, exit_code=EXIT_USAGE, *, http_status=None, details=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.http_status = http_status or _HTTP_BY_EXIT.get(exit_code, 400)
        self.details = dict(details or {})

    def as_payload(self):
        return {"code": self.code, "message": self.message, "details": self.details}


def not_found(what):
    return BrokerError("not_found", f"No such {what}", EXIT_STATE, http_status=404)
