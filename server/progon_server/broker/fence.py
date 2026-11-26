"""The end-of-run fence of a grant: close admission, wait for what was admitted, verify, attest.

`close` is atomic and final (no reopen): from its ACK on, the broker refuses the requests that create effects
(container create/start/exec, pull, build, commit, network and volume create, network connect). Removals,
reads and the quiesce calls themselves stay allowed. A request counts as in flight from its entry into the
broker (before it waits for the VM-wide preparation lock and before any job record exists) until it ends with a
definite outcome. An outcome that cannot be classified (a transport failure after bytes were sent, an unclassified
exception) or a broker restart with requests in flight sets `uncertain`, which refuses `wait` and `verified` for
the rest of the run: nothing resolves it automatically.

State is `<proxy dir>/fence.json`, the in-flight journal `<proxy dir>/fence-journal.json`; both are owned by the
server and removed with the proxy directory.
"""

import json
import threading
import time

from progon_server.broker.context import atomic_write_json, proxy_dir, utc_now
from progon_server.broker.errors import EXIT_STATE, BrokerError

STATE_FILE = "fence.json"
JOURNAL_FILE = "fence-journal.json"
DEFAULT_WAIT_SECONDS = 300
MAX_WAIT_SECONDS = 900
POLL_SECONDS = 0.25

# Request classes (see policy.request_class).
CONTROL, READ, COUNTED, CLOSES = "control", "read", "counted", "closes"


def _refuse(code, message, **details):
    return BrokerError(code, message, EXIT_STATE, http_status=409, details=details)


class Fence:
    def __init__(self, root, gid, *, clock=time.monotonic):
        self.directory = proxy_dir(root, gid)
        self.clock = clock
        self.condition = threading.Condition()
        self.inflight = {}
        self.counter = 0
        self.state = self._read(STATE_FILE, {})
        journal = self._read(JOURNAL_FILE, {})
        if journal:
            # The broker died with requests in flight: whatever they did is unknown.
            self.state.setdefault("uncertain", "broker restarted with requests in flight")
            self._save_state()
            self._save_journal()

    # -- persistence (best effort for the journal directory missing in unit tests of other parts)

    def _read(self, name, default):
        try:
            value = json.loads((self.directory / name).read_text())
            return value if isinstance(value, type(default)) else default
        except (OSError, ValueError):
            return default

    def _save_state(self):
        try:
            atomic_write_json(self.directory / STATE_FILE, self.state)
        except OSError:
            pass

    def _save_journal(self):
        try:
            atomic_write_json(self.directory / JOURNAL_FILE, {str(k): v for k, v in self.inflight.items()})
        except OSError:
            pass

    # -- requests

    def enter(self, kind, label):
        """Admit a request; returns a token to pass to `leave`, or None for requests that are not counted."""
        if kind in (CONTROL, READ):
            return None
        with self.condition:
            if kind == CLOSES and self.state.get("closed_at"):
                raise BrokerError("admission_closed", "The run's end fence is closed: this request is refused",
                                  EXIT_STATE, http_status=403, details={"closed_at": self.state["closed_at"]})
            self.counter += 1
            token = self.counter
            self.inflight[token] = label[:200]
            self._save_journal()
            return token

    def leave(self, token, uncertain=None):
        if token is None:
            return
        with self.condition:
            self.inflight.pop(token, None)
            if uncertain and not self.state.get("uncertain"):
                self.state["uncertain"] = "%s (%s)" % (uncertain, "request " + str(token))[:200]
                self._save_state()
            self._save_journal()
            self.condition.notify_all()

    # -- the calls

    def snapshot(self):
        with self.condition:
            return {key: self.state.get(key) for key in ("closed_at", "waited_ok_at", "verified_at", "uncertain",
                                                         "runner_id")} | {"in_flight": len(self.inflight)}

    def close(self, runner_id):
        with self.condition:
            if not self.state.get("closed_at"):
                self.state.update(closed_at=utc_now(), runner_id=runner_id)
                self._save_state()
            return {"closed_at": self.state["closed_at"], "in_flight": len(self.inflight)}

    def _need_closed(self):
        if not self.state.get("closed_at"):
            raise _refuse("not_closed", "Close the fence first")
        if self.state.get("uncertain"):
            raise _refuse("fence_uncertain", "An effect of a request cannot be classified: %s" % self.state["uncertain"],
                          reason=self.state["uncertain"])

    def wait(self, seconds, job_states):
        """Wait until no request is in flight and no job of the grant runs. `job_states()` lists job states."""
        seconds = min(max(seconds, 1), MAX_WAIT_SECONDS)
        with self.condition:
            self._need_closed()
        deadline = self.clock() + seconds
        while True:
            with self.condition:
                self._need_closed()
                busy = len(self.inflight)
            states = list(job_states())
            if "unknown" in states:
                raise _refuse("quiesce_unknown", "A preparation job of the grant is in state unknown", jobs=states)
            running = [s for s in states if s == "running"]
            if not busy and not running:
                break
            if self.clock() >= deadline:
                raise _refuse("quiesce_timeout", "Requests or jobs of the grant are still in flight",
                              in_flight=busy, running_jobs=len(running))
            with self.condition:
                self.condition.wait(POLL_SECONDS)
        with self.condition:
            self._need_closed()
            self.state["waited_ok_at"] = utc_now()
            self._save_state()
            return {"waited_ok_at": self.state["waited_ok_at"], "jobs": states}

    def verify(self, job_states, inventory):
        """Record the attestation of the project's final verification if the CURRENT state is clean.

        `inventory()` returns (runner_ok, other container descriptions).
        """
        with self.condition:
            self._need_closed()
            if not self.state.get("waited_ok_at"):
                raise _refuse("not_waited", "Wait first")
            busy = len(self.inflight)
        states = list(job_states())
        if busy or any(s in ("running", "unknown") for s in states):
            raise _refuse("quiesce_timeout", "Requests or jobs of the grant are in flight",
                          in_flight=busy, jobs=states)
        runner_ok, others = inventory()
        if not runner_ok:
            raise _refuse("runner_changed", "The protected run container is not the one recorded for the grant")
        if others:
            raise _refuse("containers_remain", "Containers of the grant other than the runner exist",
                          containers=others[:20], total=len(others))
        with self.condition:
            self._need_closed()
            self.state["verified_at"] = self.state.get("verified_at") or utc_now()
            self._save_state()
            return {"verified_at": self.state["verified_at"]}
