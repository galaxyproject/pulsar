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
from .test_utils import (
    temp_directory,
    wait_for,
)

GALAXY = "galaxy.example.org"
OTHER = "data.example.org"
FAST = {"interval_start": .001, "interval_step": 0, "interval_max": .001}


class _Clock:

    def __init__(self):
        self.now = 0.0
        self.reads = 0

    def __call__(self):
        self.reads += 1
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


class _CountingGate(StagingGate):
    """Counts the transfers held in it, and how often each thread asked to go ahead."""

    def __init__(self, **kwds):
        super().__init__(**kwds)
        self.waits = 0
        self.asked: Counter = Counter()

    def wait(self, *args, **kwds):
        self.waits += 1
        return super().wait(*args, **kwds)

    def paused(self):
        # Asked each time a held transfer checks whether it may go ahead.
        self.asked[threading.get_ident()] += 1
        return super().paused()


def _executor(gate, max_retries=1):
    return RetryActionExecutor(gate=gate, max_retries=max_retries, **FAST)


def _staging_to(host):
    """A staging action whose target is ``host``, or a local one for ``None``."""
    return SimpleNamespace(ssh_host=host)


def _hold(executor, host=GALAXY, was_cancelled=None):
    return executor.hold(_staging_to(host), was_cancelled)


def _execute_in_thread(executor, target, host=GALAXY, was_cancelled=None):
    outcome = {}

    def run():
        try:
            outcome["result"] = executor.execute(target.transfer, hold=_hold(executor, host, was_cancelled))
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=run, daemon=True)  # A failed test must not hang the run.
    thread.start()
    return thread, outcome


def test_staging_target_is_the_host_of_a_url_without_credentials():
    action = RemoteTransferAction({"path": "/galaxy/files/1.dat"}, url=f"https://user:secret@{GALAXY}:8443/api/jobs/1/files?job_key=x")
    assert staging_target(action) == f"{GALAXY}:8443"


def test_staging_target_is_spelled_one_way_for_each_host():
    for url in (f"https://{GALAXY.upper()}/api/jobs/1/files", f"https://{GALAXY}:443/api/jobs/2/files"):
        assert staging_target(RemoteTransferAction({"path": "/galaxy/files/1.dat"}, url=url)) == f"{GALAXY}:443"


def test_staging_target_of_an_ssh_transfer_is_its_host():
    action = ScpTransferAction({"path": "/galaxy/files/1.dat"}, ssh_user="u", ssh_host=GALAXY, ssh_port=22)
    assert staging_target(action) == GALAXY


def test_local_staging_has_no_target():
    assert staging_target(CopyAction({"path": "/galaxy/files/1.dat"})) is None


def test_without_a_circuit_breaker_retries_run_out_as_before():
    target = _Target()
    with pytest.raises(ConnectionError):
        executor = _executor(StagingGate(), max_retries=2)
        executor.execute(target.transfer, hold=_hold(executor))
    assert target.attempts == 3


def test_open_circuit_holds_transfers_without_spending_retries():
    clock = _Clock()
    gate = StagingGate(failure_threshold=2, probe_interval=10, poll_interval=.001, clock=clock)
    target = _Target()
    thread, outcome = _execute_in_thread(_executor(gate, max_retries=1), target)

    # One retry would have failed the transfer after its second attempt.
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")
    assert target.attempts == 2
    for _ in range(3):
        # Each probe is one more attempt, which fails and holds the transfer again.
        clock.now += 10
        expected = target.attempts + 1
        wait_for(lambda: target.attempts, "a probe", until=lambda attempts, expected=expected: attempts == expected)
    assert thread.is_alive()

    target.down = False
    clock.now += 10
    thread.join(5)
    assert outcome == {"result": "transferred"}


def test_held_transfers_wait_until_the_probe_succeeds():
    clock = _Clock()
    gate = _CountingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    galaxy = _Target()
    first, first_outcome = _execute_in_thread(_executor(gate), galaxy)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")
    second, second_outcome = _execute_in_thread(_executor(gate), galaxy)
    wait_for(lambda: gate.asked[second.ident], "the second transfer to be held", until=lambda asked: asked >= 2)
    # Held, not attempted.
    assert galaxy.attempts == 1

    galaxy.down = False
    clock.now += 10
    first.join(5)
    second.join(5)
    assert first_outcome == second_outcome == {"result": "transferred"}
    # The probe, then the other held transfer.
    assert galaxy.attempts == 3


def test_held_transfers_share_one_probe_per_interval():
    clock = _Clock()
    gate = StagingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    galaxy = _Target()
    first, _ = _execute_in_thread(_executor(gate), galaxy)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")
    second, _ = _execute_in_thread(_executor(gate), galaxy)

    clock.now += 10
    wait_for(lambda: galaxy.attempts, "the probe", until=lambda attempts: attempts == 2)
    # The held transfers have asked the gate again many times since, and none was let through.
    reads = clock.reads
    wait_for(lambda: clock.reads, "the transfers to poll the gate", until=lambda now: now >= reads + 20)
    assert galaxy.attempts == 2
    assert first.is_alive() and second.is_alive()

    gate.stop()
    first.join(5)
    second.join(5)


def test_open_circuit_does_not_hold_transfers_to_other_hosts():
    gate = StagingGate(failure_threshold=1, probe_interval=60, poll_interval=.001)
    galaxy = _Target()
    thread, _ = _execute_in_thread(_executor(gate), galaxy)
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
    clock = _Clock()
    gate = _CountingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    galaxy = _Target()
    held, held_outcome = _execute_in_thread(_executor(gate), galaxy)
    wait_for(lambda: gate.circuit_open(GALAXY), "the circuit to open")

    executor = RetryActionExecutor(gate=gate)
    skipped = executor.execute(galaxy.transfer, hold=_hold(executor, was_cancelled=lambda: True))
    assert skipped is None
    assert gate.circuit_open(GALAXY)
    asked = gate.asked[held.ident]
    wait_for(lambda: gate.asked[held.ident], "the held transfer to ask again", until=lambda now: now >= asked + 2)
    assert galaxy.attempts == 1

    gate.stop()
    held.join(5)
    assert isinstance(held_outcome["error"], StagingInterrupted)


def test_permanent_error_from_a_probe_closes_the_circuit():
    class Forbidden(Exception):
        pass

    def refused():
        raise Forbidden()

    clock = _Clock()
    gate = StagingGate(failure_threshold=1, probe_interval=10, poll_interval=.001, clock=clock)
    assert gate.record_failure(GALAXY, ConnectionError())
    clock.now += 10
    executor = RetryActionExecutor(gate=gate, should_retry=lambda e: not isinstance(e, Forbidden))
    with pytest.raises(Forbidden):
        executor.execute(refused, hold=_hold(executor))
    # The host answered.
    assert not gate.circuit_open(GALAXY)


def test_permanent_errors_fail_at_once_and_do_not_open_the_circuit():
    class Forbidden(Exception):
        pass

    def refused():
        raise Forbidden()

    gate = StagingGate(failure_threshold=1)
    executor = RetryActionExecutor(
        gate=gate, max_retries=5, should_retry=lambda e: not isinstance(e, Forbidden), **FAST
    )
    with pytest.raises(Forbidden):
        executor.execute(refused, hold=_hold(executor))
    assert executor.execute(_Target(down=False).transfer, hold=_hold(executor)) == "transferred"


def test_failures_while_paused_do_not_spend_retries():
    with temp_directory() as directory:
        pause_file = os.path.join(directory, "staging_paused")
        gate = _CountingGate(pause_file=pause_file, poll_interval=.001)
        galaxy = _Target()

        def pause_then_fail():
            # Paused while the transfer was already under way.
            open(pause_file, "w").close()
            return galaxy.transfer()

        outcome = {}

        def run():
            executor = _executor(gate, max_retries=-1)
            outcome["result"] = executor.execute(pause_then_fail, hold=_hold(executor))

        thread = threading.Thread(target=run, daemon=True)  # A failed test must not hang the run.
        thread.start()
        # Back in the gate after its failure, rather than failed.
        wait_for(lambda: gate.waits, "the transfer to be held", until=lambda waits: waits >= 2)
        galaxy.down = False
        os.remove(pause_file)
        thread.join(5)
        assert outcome == {"result": "transferred"}


def test_cancelled_job_stops_waiting():
    with temp_directory() as directory:
        pause_file = os.path.join(directory, "staging_paused")
        open(pause_file, "w").close()
        cancelled = threading.Event()
        gate = StagingGate(pause_file=pause_file, poll_interval=.001)
        local = _Target(down=False)
        thread, outcome = _execute_in_thread(_executor(gate), local, host=None, was_cancelled=cancelled.is_set)
        cancelled.set()
        thread.join(5)
        # Skipped, not transferred.
        assert outcome == {"result": None}
        assert local.attempts == 0


@pytest.mark.parametrize("interval", [0, -1])
def test_probe_interval_must_be_positive(interval):
    with pytest.raises(ValueError, match="staging_circuit_probe_interval"):
        StagingGate(failure_threshold=1, probe_interval=interval)


def test_a_lone_job_failing_for_its_own_reason_still_runs_out_of_retries():
    def denied():
        raise PermissionError("cannot write the job's file")

    gate = StagingGate(failure_threshold=2, probe_interval=.001, poll_interval=.001)
    executor = RetryActionExecutor(gate=gate, max_retries=3, should_retry=is_transient_http_error, **FAST)
    outcome = {}

    def run():
        try:
            executor.execute(denied, hold=_hold(executor))
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=run, daemon=True)  # A failed test must not hang the run.
    thread.start()
    thread.join(5)
    try:
        # Says nothing about whether Galaxy is up, so it must not open the circuit.
        assert not thread.is_alive()
        assert isinstance(outcome["error"], PermissionError)
        assert not gate.circuit_open(GALAXY)
    finally:
        gate.stop()


def test_an_executor_with_a_gate_holds_transfers_given_no_hold_while_paused():
    with temp_directory() as directory:
        pause_file = os.path.join(directory, "staging_paused")
        open(pause_file, "w").close()
        gate = _CountingGate(pause_file=pause_file, poll_interval=.001)
        executor = _executor(gate)
        local = _Target(down=False)
        outcome = {}

        def run():
            outcome["result"] = executor.execute(local.transfer)

        thread = threading.Thread(target=run, daemon=True)  # A failed test must not hang the run.
        thread.start()
        wait_for(lambda: gate.asked[thread.ident], "the transfer to be held", until=lambda asked: asked >= 2)
        assert local.attempts == 0

        os.remove(pause_file)
        thread.join(5)
        assert outcome == {"result": "transferred"}
