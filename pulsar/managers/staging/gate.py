"""Hold staging back while it cannot succeed, so jobs outlast an outage instead of failing.

Two things hold a transfer:

* the pause file - an admin creates it before a planned downtime of what Pulsar stages
  from and to, and removes it afterwards. It holds every transfer.
* a circuit breaker per host. It opens after ``failure_threshold`` consecutive failures
  of transfers to that host that show it is unreachable, with no success between them, from whichever jobs.
  While it is open, one transfer is let through every ``probe_interval``, and the first
  that succeeds closes it.

A held transfer is neither attempted nor counted against its retries, so a job
waits out an outage of any length and resumes once the host is reachable again.
"""

import logging
import os
import threading
import time
from typing import (
    Callable,
    Dict,
    Optional,
)
from urllib.parse import urlsplit

from pulsar.client.action_mapper import UNSET_ACTION_KWD
from pulsar.client.transport.transient import is_host_unreachable

log = logging.getLogger(__name__)

DEFAULT_PAUSE_FILE_NAME = "staging_paused"
DEFAULT_PROBE_INTERVAL = 60.0
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_PORTS = {"http": 80, "https": 443}


class StagingInterrupted(BaseException):
    """Pulsar started shutting down while a job's staging was held back or waiting.

    A ``BaseException``, like ``KeyboardInterrupt``: staging records every ``Exception`` as a
    failed transfer, and a job interrupted by a shutdown must not fail. It stays indexed,
    and recovery stages it after the restart.
    """


def staging_target(action) -> Optional[str]:
    """The host a staging action transfers to or from, or ``None`` for one that stays local."""
    url = getattr(action, "url", None)
    if isinstance(url, str) and url:
        # Spelled one way for each host, whatever its URLs write, and without the
        # userinfo, which can hold a password.
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        port = parts.port or DEFAULT_PORTS.get(parts.scheme)
        return f"{parts.hostname}:{port}" if port else parts.hostname
    ssh_host = getattr(action, "ssh_host", None)
    if isinstance(ssh_host, str) and ssh_host and ssh_host != UNSET_ACTION_KWD:
        return ssh_host.lower()
    return None


class _TransferHold:
    """A gate's hold on one transfer, asked by the retry loop around each of its attempts."""

    def __init__(
        self,
        gate: "StagingGate",
        target: Optional[str],
        was_cancelled: Optional[Callable[[], Optional[bool]]],
    ) -> None:
        self._gate = gate
        self._target = target
        self._was_cancelled = was_cancelled

    def wait(self, description: Optional[str] = None) -> bool:
        return self._gate.wait(self._target, self._was_cancelled, description)

    def sleep(self, seconds: float) -> None:
        self._gate.sleep(seconds)

    def failed(self, exc: BaseException) -> bool:
        return self._gate.record_failure(self._target, exc)

    def refused(self) -> None:
        # A permanent error is an answer, so the target is reachable.
        self._gate.record_success(self._target)

    def succeeded(self) -> None:
        # An action that skips a job cancelled since the gate let it through says
        # nothing about the target; recording it would let held jobs out while it is down.
        if self._was_cancelled is None or not self._was_cancelled():
            self._gate.record_success(self._target)


class _Circuit:

    def __init__(self) -> None:
        self.consecutive_failures = 0
        self.open = False
        self.next_probe_at = 0.0


class StagingGate:
    """Decides, before each transfer attempt, whether it may go ahead; shared by a manager's jobs."""

    def __init__(
        self,
        pause_file: Optional[str] = None,
        failure_threshold: Optional[int] = None,
        probe_interval: float = DEFAULT_PROBE_INTERVAL,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold is not None and failure_threshold < 1:
            raise ValueError(
                f"staging_circuit_failures must be at least 1, or unset for no circuit breaker, not {failure_threshold!r}"
            )
        if probe_interval <= 0:
            # Held transfers would probe the host back to back, with no backoff.
            raise ValueError(f"staging_circuit_probe_interval must be above 0, not {probe_interval!r}")
        self.pause_file = pause_file
        self.failure_threshold = failure_threshold
        self.probe_interval = probe_interval
        self.poll_interval = poll_interval
        self._clock = clock
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._circuits: Dict[str, _Circuit] = {}

    def hold(self, action, was_cancelled: Optional[Callable[[], Optional[bool]]] = None) -> _TransferHold:
        """The hold on transferring staging ``action`` for a job, for ``RetryActionExecutor.execute``."""
        return _TransferHold(self, staging_target(action), was_cancelled)

    def stop(self) -> None:
        """Interrupt every held transfer, and every one sleeping between retries."""
        self._stopping.set()

    def stopping(self) -> bool:
        return self._stopping.is_set()

    def paused(self) -> bool:
        return self.pause_file is not None and os.path.exists(self.pause_file)

    def circuit_open(self, target: str) -> bool:
        with self._lock:
            circuit = self._circuits.get(target)
            return circuit is not None and circuit.open

    def wait(
        self,
        target: Optional[str],
        was_cancelled: Optional[Callable[[], Optional[bool]]] = None,
        description: Optional[str] = None,
    ) -> bool:
        """Return ``True`` once a transfer to ``target`` may be attempted.

        Returns ``False`` at once for a cancelled job, whose transfer is then skipped.
        Raises :class:`StagingInterrupted` when Pulsar shuts down.
        """
        held_because = None
        while True:
            if self._stopping.is_set():
                raise StagingInterrupted()
            if was_cancelled is not None and was_cancelled():
                return False
            reason = self._admit(target)
            if reason is None:
                if held_because is not None:
                    log.info("Resuming %s", description or "staging")
                return True
            if reason != held_because:
                log.info("Holding %s: %s", description or "staging", reason)
                held_because = reason
            self._stopping.wait(self.poll_interval)

    def sleep(self, seconds: float) -> None:
        """Sleep between retries; raises :class:`StagingInterrupted` when Pulsar shuts down."""
        if self._stopping.wait(seconds):
            raise StagingInterrupted()

    def record_failure(self, target: Optional[str], exc: BaseException) -> bool:
        """Record a transient failure; true if the gate now holds transfers to ``target``.

        The caller then waits in :meth:`wait` instead of spending one of its retries.
        Only a failure that shows ``target`` is unreachable counts towards opening its
        circuit: any other, such as a full disk, would hold a job that fails for its own
        reason forever.
        """
        if self.paused():
            return True
        if target is None or self.failure_threshold is None or not is_host_unreachable(exc):
            return False
        with self._lock:
            circuit = self._circuits.setdefault(target, _Circuit())
            circuit.consecutive_failures += 1
            if circuit.open:
                return True
            if circuit.consecutive_failures < self.failure_threshold:
                return False
            circuit.open = True
            circuit.next_probe_at = self._clock() + self.probe_interval
            failures = circuit.consecutive_failures
        log.warning(
            "%d consecutive transfers to %s failed, holding all staging to it until it is reachable again",
            failures,
            target,
        )
        return True

    def record_success(self, target: Optional[str]) -> None:
        if target is None or self.failure_threshold is None:
            return
        with self._lock:
            circuit = self._circuits.pop(target, None)
        if circuit is not None and circuit.open:
            log.info("%s is reachable again, resuming staging to it", target)

    def _admit(self, target: Optional[str]) -> Optional[str]:
        """Let a transfer to ``target`` through and return ``None``, or say why it is held.

        While the circuit is open, the first caller after each ``probe_interval`` claims
        the probe: it is let through, and the next probe is scheduled.
        """
        if self.paused():
            return f"staging is paused, remove {self.pause_file} to resume it"
        if target is None or self.failure_threshold is None:
            return None
        with self._lock:
            circuit = self._circuits.get(target)
            if circuit is None or not circuit.open:
                return None
            now = self._clock()
            if now < circuit.next_probe_at:
                return f"{target} is unreachable"
            circuit.next_probe_at = now + self.probe_interval
        log.info("Probing whether %s is reachable again", target)
        return None


__all__ = (
    "DEFAULT_PAUSE_FILE_NAME",
    "StagingGate",
    "StagingInterrupted",
    "staging_target",
)
