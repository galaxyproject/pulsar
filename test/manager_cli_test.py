import os
from types import SimpleNamespace
from unittest import mock

from pulsar.managers import status
from pulsar.managers.queued_cli import CliQueueManager
from pulsar.managers.util import runner_states
from pulsar.managers.util.cli.job.lsf import LSF
from pulsar.managers.util.cli.job.slurm import Slurm
from .test_utils import (
    BaseManagerTestCase,
    temp_directory,
)

EXTERNAL_ID = "4321"
BJOBS_EXIT = "EXIT\n"
# Stands in for Slurm's sbatch, records the arguments it receives one per line.
SBATCH = """#!/bin/sh
printf '%s\\n' "$@" > "$(dirname "$0")/arguments"
echo "Submitted batch job 4321"
"""
BJOBS_MEMLIMIT = "Job <4321>\n TERM_MEMLIMIT: job killed after reaching LSF memory usage limit.\n"


class _StubShell:
    def __init__(self, responses):
        self.responses = responses
        self.commands = []

    def execute(self, command):
        self.commands.append(command)
        return SimpleNamespace(stdout=self.responses[command], stderr="", returncode=0)


class _SlurmWithoutFailureReason(Slurm):
    def get_failure_reason(self, job_id):
        return None


class CliManagerTest(BaseManagerTestCase):

    def setUp(self):
        super().setUp()
        self.manager = CliQueueManager("_default_", self.app)
        self.addCleanup(self.manager.shutdown)
        self.job_id = self.manager.setup_job("123", "tool1", "1.0.0")
        self.manager._register_external_id(self.job_id, EXTERNAL_ID)

    def _use_plugins(self, shell, job_interface):
        self.manager.cli_interface = SimpleNamespace(get_plugins=lambda *args: (shell, job_interface))

    def _lsf_shell(self, failure_reason):
        job_interface = LSF()
        return _StubShell(
            {
                job_interface.get_single_status(EXTERNAL_ID): BJOBS_EXIT,
                job_interface.get_failure_reason(EXTERNAL_ID): failure_reason,
            }
        ), job_interface

    def test_lsf_memory_limit_is_reported(self):
        self._use_plugins(*self._lsf_shell(BJOBS_MEMLIMIT))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) == runner_states.MEMORY_LIMIT_REACHED

    def test_lsf_other_failure_has_no_reason(self):
        self._use_plugins(*self._lsf_shell("Job <4321>\nExited with exit code 1.\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) is None

    def test_plugin_without_failure_reason_runs_no_extra_command(self):
        job_interface = _SlurmWithoutFailureReason()
        status_command = job_interface.get_single_status(EXTERNAL_ID)
        shell = _StubShell({status_command: "JOBID ST\n4321 F\n"})
        self._use_plugins(shell, job_interface)
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert shell.commands == [status_command]
        assert self.manager.runner_state(self.job_id) is None

    def test_failure_to_get_reason_still_fails_job(self):
        shell, job_interface = self._lsf_shell(BJOBS_MEMLIMIT)
        del shell.responses[job_interface.get_failure_reason(EXTERNAL_ID)]
        self._use_plugins(shell, job_interface)
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) is None

    def _slurm_shell(self, short_state, failure_reason):
        job_interface = Slurm()
        return _StubShell(
            {
                job_interface.get_single_status(EXTERNAL_ID): f"JOBID ST\n{EXTERNAL_ID} {short_state}\n",
                job_interface.get_failure_reason(EXTERNAL_ID): failure_reason,
            }
        ), job_interface

    def test_slurm_timeout_is_reported(self):
        self._use_plugins(*self._slurm_shell("TO", f"JobId={EXTERNAL_ID} JobState=TIMEOUT Reason=TimeLimit\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) == runner_states.WALLTIME_REACHED

    def test_slurm_out_of_memory_is_reported(self):
        self._use_plugins(*self._slurm_shell("OOM", f"JobId={EXTERNAL_ID} JobState=OUT_OF_MEMORY Reason=OutOfMemory\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) == runner_states.MEMORY_LIMIT_REACHED

    def test_slurm_reason_falls_back_to_sacct_output(self):
        self._use_plugins(*self._slurm_shell("OOM", f"{EXTERNAL_ID}|OUT_OF_MEMORY\n{EXTERNAL_ID}.batch|OUT_OF_MEMORY\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) == runner_states.MEMORY_LIMIT_REACHED

    def test_slurm_node_failure_preemption_and_cancel_are_reported(self):
        for short_state, long_state, expected in (
            ("NF", "NODE_FAIL", runner_states.NODE_FAILURE),
            ("PR", "PREEMPTED", runner_states.PREEMPTED),
            ("CA", "CANCELLED", runner_states.CANCELLED),
        ):
            self._use_plugins(*self._slurm_shell(short_state, f"JobId={EXTERNAL_ID} JobState={long_state} Reason=None\n"))
            assert self.manager.get_status(self.job_id) == status.FAILED
            assert self.manager.runner_state(self.job_id) == expected

    def test_slurm_signal_is_passed_on(self):
        self._use_plugins(*self._slurm_shell("F", f"JobId={EXTERNAL_ID} JobState=FAILED Reason=RaisedSignal:9(Killed)\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) is None
        assert self.manager.runner_state_message(self.job_id) == "Slurm reported: RaisedSignal:9(Killed)"

    def test_slurm_ordinary_failure_has_no_reason(self):
        self._use_plugins(*self._slurm_shell("F", f"JobId={EXTERNAL_ID} JobState=FAILED Reason=NonZeroExitCode\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) is None

    def test_slurm_preempted_job_is_finished(self):
        self._use_plugins(*self._slurm_shell("PR", f"JobId={EXTERNAL_ID} JobState=PREEMPTED Reason=None\n"))
        assert self.manager.get_status(self.job_id) == status.FAILED

    def test_slurm_job_gone_from_squeue_uses_sacct(self):
        job_interface = Slurm()
        shell = _StubShell(
            {
                job_interface.get_single_status(EXTERNAL_ID): "JOBID ST\n",
                f"sacct -o JobIDRaw,State -P -n -j {EXTERNAL_ID}": f"{EXTERNAL_ID}|TIMEOUT\n{EXTERNAL_ID}.batch|CANCELLED\n",
                job_interface.get_failure_reason(EXTERNAL_ID): f"{EXTERNAL_ID}|TIMEOUT\n",
            }
        )
        self._use_plugins(shell, job_interface)
        assert self.manager.get_status(self.job_id) == status.FAILED
        assert self.manager.runner_state(self.job_id) == runner_states.WALLTIME_REACHED

    def test_slurm_without_accounting_completes_aged_out_job(self):
        job_interface = Slurm()
        command = f"sacct -o JobIDRaw,State -P -n -j {EXTERNAL_ID}"
        shell = _StubShell({job_interface.get_single_status(EXTERNAL_ID): "JOBID ST\n", command: ""})
        shell.execute = lambda c: SimpleNamespace(
            stdout=shell.responses[c],
            stderr="Slurm accounting storage is disabled\n" if c == command else "",
            returncode=1 if c == command else 0,
        )
        self._use_plugins(shell, job_interface)
        assert self.manager.get_status(self.job_id) == status.COMPLETE
        assert job_interface.sacct_available is False


class CliManagerSubmitTest(BaseManagerTestCase):

    def _sbatch_arguments(self, submit_params, **manager_options):
        """Launch a job and return the arguments sbatch got before the job script."""
        manager = CliQueueManager("_default_", self.app, job_plugin="Slurm", **manager_options)
        self.addCleanup(manager.shutdown)
        job_id = manager.setup_job("123", "tool1", "1.0.0")
        with temp_directory() as bin_directory:
            sbatch = os.path.join(bin_directory, "sbatch")
            with open(sbatch, "w") as f:
                f.write(SBATCH)
            os.chmod(sbatch, 0o755)
            path = os.pathsep.join([bin_directory, os.environ["PATH"]])
            with mock.patch.dict(os.environ, {"PATH": path}):
                manager.launch(job_id, "echo hi", submit_params=submit_params)
            with open(os.path.join(bin_directory, "arguments")) as f:
                *arguments, script = f.read().splitlines()
        assert manager._external_id(job_id) == EXTERNAL_ID
        assert os.path.dirname(script) == manager.job_directory(job_id).job_directory
        return arguments

    def test_submits_without_native_specification(self):
        assert self._sbatch_arguments({}) == []

    def test_client_native_specification_reaches_sbatch(self):
        arguments = self._sbatch_arguments({"native_specification": "--partition=milan --mem=20G -t 4-0"})
        assert arguments == ["--partition=milan", "--mem=20G", "-t", "4-0"]

    def test_native_specification_is_not_interpreted_by_shell(self):
        arguments = self._sbatch_arguments({"native_specification": "--comment='two words' --chdir=$HOME; exit 1 #"})
        assert arguments == ["--comment=two words", "--chdir=$HOME;", "exit", "1", "#"]

    def test_manager_native_specification_overrides_client(self):
        arguments = self._sbatch_arguments(
            {"native_specification": "--partition=milan"}, native_specification="--partition=galaxy"
        )
        assert arguments == ["--partition=galaxy"]

    def test_empty_manager_native_specification_ignores_client(self):
        assert self._sbatch_arguments({"native_specification": "--partition=milan"}, native_specification="") == []
