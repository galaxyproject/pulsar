"""Tests for :class:`pulsar.managers.staging.gate.StagingGate` and the retries it holds back."""
import os
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from pulsar.client.action_mapper import (
    CopyAction,
    RemoteTransferAction,
    ScpTransferAction,
)
from pulsar.client.transport.transient import is_transient_http_error
from pulsar.managers.staging.gate import (
    staging_target,
    StagingGate,
    StagingInterrupted,
)
from pulsar.managers.util.retry import RetryActionExecutor
from .test_utils import wait_for

GALAXY = "galaxy.example.org"
OTHER = "data.example.org"
FAST = {"interval_start": .001, "interval_step": 0, "interval_max": .001}
SOURCE = {"path": "/galaxy/files/1.dat"}


class _Clock:

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class _Target:
    """A host that fails every transfer while it is down."""

    def __init__(self, down=True):
        self.down = down
        self.attempts = 0

    def transfer(self):
        self.attempts += 1
        if self.down:
            raise ConnectionError("unreachable")
        return "transferred"


class _Forbidden(Exception):
    """A permanent error: the host answered."""


def _refused():
    raise _Forbidden()


class _CountingGate(StagingGate):
    """Counts how often each thread asked whether its transfer may go ahead."""

    def __init__(self, **kwds):
        super().__init__(**kwds)
        self.asked: Counter = Counter()

    def paused(self):
        # Asked before each attempt, after each failure, and on each poll while held.
        self.asked[threading.get_ident()] += 1
        return super().paused()

    def wait_for_asks(self, thread, more, what):
        asked = self.asked[thread.ident]
        wait_for(lambda: self.asked[thread.ident], what, until=lambda now: now >= asked + more)


@pytest.fixture
def pause_file(tmp_path):
    return str(tmp_path / "staging_paused")


def _executor(gate, max_retries=1, **kwds):
    return RetryActionExecutor(gate=gate, max_retries=max_retries, **FAST, **kwds)


def _hold(executor, host=GALAXY, was_cancelled=None):
    # A staging action whose target is ``host``, or a local one for ``None``.
    return executor.hold(SimpleNamespace(ssh_host=host), was_cancelled)


def _in_thread(call):
    outcome = {}

    def run():
        try:
            outcome["result"] = call()
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=run, daemon=True)  # A failed test must not hang the run.
    thread.start()
    return thread, outcome


def _execute_in_thread(executor, transfer, host=GALAXY, was_cancelled=None):
    return _in_thread(lambda: executor.execute(transfer, hold=_hold(executor, host, was_cancelled)))


@pytest.mark.parametrize("action,target", [
    (RemoteTransferAction(SOURCE, url=f"https://user:secret@{GALAXY}:8443/api/jobs/1/files?job_key=x"), f"{GALAXY}:8443"),
    (RemoteTransferAction(SOURCE, url=f"https://{GALAXY.upper()}/api/jobs/1/files"), f"{GALAXY}:443"),
    (RemoteTransferAction(SOURCE, url=f"https://{GALAXY}:443/api/jobs/2/files"), f"{GALAXY}:443"),
    (ScpTransferAction(SOURCE, ssh_user="u", ssh_host=GALAXY, ssh_port=22), GALAXY),
    (CopyAction(SOURCE), None),
], ids=["no-credentials", "case", "default-port", "ssh", "local"])
def test_staging_target(action, target):
    assert staging_target(action) == target


def test_open_circuit_holds_transfers_without_spending_retries():
    clock = _Clock()
    gate = StagingGate(failure_threshold=2, probe_interval=10, poll_interval=.001, clock=clock)
    galaxy = _Target()
    thread, outcome = _execute_in_thread(_executor(gate, max_retries=1), galaxy.transfer)

    # One retry would have failed the transfer after its second attempt.
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")
    assert galaxy.attempts == 2
    for _ in range(3):
        # Each probe is one more attempt, which fails and holds the transfer again.
        clock.now += 10
        expected = galaxy.attempts + 1
        wait_for(lambda: galaxy.attempts, "a probe", until=lambda attempts, expected=expected: attempts == expected)
    assert thread.is_alive()

    galaxy.down = False
    clock.now += 10
    thread.join(5)
    assert outcome == {"result": "transferred"}


def test_held_transfers_share_one_probe_and_resume_when_it_succeeds():
    clock = _Clock()
    gate = _CountingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    galaxy = _Target()
    first, first_outcome = _execute_in_thread(_executor(gate), galaxy.transfer)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")
    second, second_outcome = _execute_in_thread(_executor(gate), galaxy.transfer)
    gate.wait_for_asks(second, 2, "the second transfer to be held")
    assert galaxy.attempts == 1

    clock.now += 10
    wait_for(lambda: galaxy.attempts, "the probe", until=lambda attempts: attempts == 2)
    # Both transfers have asked again since, and neither was let through.
    for thread in (first, second):
        gate.wait_for_asks(thread, 2, "the transfers to be held again")
    assert galaxy.attempts == 2

    galaxy.down = False
    clock.now += 10
    first.join(5)
    second.join(5)
    assert first_outcome == second_outcome == {"result": "transferred"}
    # The second probe, then the other held transfer.
    assert galaxy.attempts == 4


def test_open_circuit_does_not_hold_transfers_to_other_hosts():
    gate = StagingGate(failure_threshold=1, probe_interval=60, poll_interval=.001)
    thread, _ = _execute_in_thread(_executor(gate), _Target().transfer)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")

    executor = _executor(gate)
    assert executor.execute(_Target(down=False).transfer, hold=_hold(executor, OTHER)) == "transferred"
    gate.stop()
    thread.join(5)


def test_a_success_between_failures_keeps_the_circuit_closed():
    gate = StagingGate(failure_threshold=2)
    assert not gate.record_failure(GALAXY, ConnectionError())
    gate.record_success(GALAXY)
    assert not gate.record_failure(GALAXY, ConnectionError())
    assert gate.record_failure(GALAXY, ConnectionError())


def test_cancelled_held_job_does_not_close_the_circuit():
    gate = _CountingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=_Clock())
    galaxy = _Target()
    held, held_outcome = _execute_in_thread(_executor(gate), galaxy.transfer)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")

    executor = _executor(gate)
    assert executor.execute(galaxy.transfer, hold=_hold(executor, was_cancelled=lambda: True)) is None
    assert gate.circuit_open(GALAXY)
    gate.wait_for_asks(held, 2, "the held transfer to ask again")
    assert galaxy.attempts == 1

    gate.stop()
    held.join(5)
    assert isinstance(held_outcome["error"], StagingInterrupted)


def test_permanent_error_from_a_probe_closes_the_circuit():
    clock = _Clock()
    gate = StagingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    assert gate.record_failure(GALAXY, ConnectionError())
    clock.now += 10
    executor = _executor(gate, should_retry=lambda e: not isinstance(e, _Forbidden))
    with pytest.raises(_Forbidden):
        executor.execute(_refused, hold=_hold(executor))
    assert not gate.circuit_open(GALAXY)


def test_a_lone_job_failing_for_its_own_reason_still_runs_out_of_retries():
    def denied():
        raise PermissionError("cannot write the job's file")

    gate = StagingGate(failure_threshold=2, probe_interval=.001, poll_interval=.001)
    thread, outcome = _execute_in_thread(_executor(gate, max_retries=3, should_retry=is_transient_http_error), denied)
    thread.join(5)
    try:
        # Says nothing about whether Galaxy is up, so it must not open the circuit.
        assert isinstance(outcome.get("error"), PermissionError)
        assert not gate.circuit_open(GALAXY)
    finally:
        gate.stop()


def test_failures_while_paused_do_not_spend_retries(pause_file):
    gate = _CountingGate(pause_file=pause_file, poll_interval=.001)
    galaxy = _Target()

    def pause_then_fail():
        # Paused while the transfer was already under way.
        open(pause_file, "w").close()
        return galaxy.transfer()

    thread, outcome = _execute_in_thread(_executor(gate, max_retries=-1), pause_then_fail)
    # Asked before the attempt and after its failure, then held rather than failed.
    wait_for(lambda: gate.asked[thread.ident], "the transfer to be held", until=lambda asked: asked >= 3)
    galaxy.down = False
    os.remove(pause_file)
    thread.join(5)
    assert outcome == {"result": "transferred"}


def test_an_executor_with_a_gate_holds_transfers_given_no_hold_while_paused(pause_file):
    open(pause_file, "w").close()
    gate = _CountingGate(pause_file=pause_file, poll_interval=.001)
    executor = _executor(gate)
    local = _Target(down=False)
    thread, outcome = _in_thread(lambda: executor.execute(local.transfer))
    gate.wait_for_asks(thread, 2, "the transfer to be held")
    assert local.attempts == 0

    os.remove(pause_file)
    thread.join(5)
    assert outcome == {"result": "transferred"}


def test_cancelled_job_stops_waiting(pause_file):
    open(pause_file, "w").close()
    cancelled = threading.Event()
    local = _Target(down=False)
    gate = StagingGate(pause_file=pause_file, poll_interval=.001)
    thread, outcome = _execute_in_thread(_executor(gate), local.transfer, host=None, was_cancelled=cancelled.is_set)
    cancelled.set()
    thread.join(5)
    # Skipped, not transferred.
    assert outcome == {"result": None}
    assert local.attempts == 0


@pytest.mark.parametrize("interval", [0, -1])
def test_probe_interval_must_be_positive(interval):
    with pytest.raises(ValueError, match="staging_circuit_probe_interval"):
        StagingGate(failure_threshold=1, probe_interval=interval)
