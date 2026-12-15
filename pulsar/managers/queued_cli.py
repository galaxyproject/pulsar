"""
Pulsar job manager that uses a CLI interface to a job queue (e.g. Torque's qsub,
qstat, etc...).
"""

from logging import getLogger
from typing import (
    cast,
    Dict,
    List,
    Optional,
    TYPE_CHECKING,
)

from pulsar.managers import status
from pulsar.managers.util.env import EnvVar
from .base.external import (
    ExternalBaseManager,
    IGNORE_SUBMISSION_SPEC_MESSAGE,
)
from .util.cli import (
    CliInterface,
    split_params,
)
from .util.cli.job import job_states
from .util.external import parse_external_id
from .util.job_script import job_script

if TYPE_CHECKING:
    from galaxy.tool_util.deps.dependencies import DependenciesDescription

    from pulsar.core import PulsarApp
    from pulsar.managers.status import StateLiteral

log = getLogger(__name__)

# Translate the CLI plugins' job states into the Pulsar status vocabulary the
# stateful manager understands. The CLI plugins are shared with Galaxy, so
# job_states resolves to galaxy.model.Job.states when Galaxy is importable
# (OK == 'ok', ERROR == 'error') and to Pulsar's local fallback enum otherwise
# (OK == 'complete', ERROR == 'failed'). Keying on the enum member rather than
# its string value keeps this correct under both bindings. Mirrors the
# JobState -> status mapping in base/base_drmaa.py.
_CLI_STATE_TO_STATUS = {
    job_states.OK: status.COMPLETE,
    job_states.RUNNING: status.RUNNING,
    job_states.QUEUED: status.QUEUED,
    job_states.ERROR: status.FAILED,
}


class CliQueueManager(ExternalBaseManager):
    manager_type = "queued_cli"

    def __init__(self, name: str, app: "PulsarApp", **kwds):
        super().__init__(name, app, **kwds)
        self.cli_interface = CliInterface()
        self.shell_params, self.job_params = split_params(kwds)
        self.native_specification = kwds.get("native_specification")

    def launch(
        self,
        job_id: str,
        command_line: str,
        submit_params: Dict[str, str] = {},
        dependencies_description: Optional["DependenciesDescription"] = None,
        env: List[EnvVar] = [],
        setup_params: Optional[Dict[str, str]] = None,
    ) -> None:
        self._check_execution_with_tool_file(job_id, command_line)
        shell, job_interface = self.__get_cli_plugins()
        stdout_path = self._job_stdout_path(job_id)
        stderr_path = self._job_stderr_path(job_id)
        job_name = self._job_name(job_id)
        command_line = self._expand_command_line(
            job_id,
            command_line,
            dependencies_description,
            job_directory=self.job_directory(job_id).job_directory,
        )
        job_script_kwargs = self._job_template_env(
            job_id, command_line=command_line, env=env, setup_params=setup_params
        )
        extra_kwargs = job_interface.job_script_kwargs(
            stdout_path, stderr_path, job_name
        )
        job_script_kwargs.update(extra_kwargs)
        script = job_script(**job_script_kwargs)
        script_path = self._write_job_script(job_id, script)
        submission_command = job_interface.submit(
            script_path, native_specification=self.__native_specification(submit_params)
        )
        cmd_out = shell.execute(submission_command)
        if cmd_out.returncode != 0:
            log.warning("Failed to submit job - command was:\n%s" % submission_command)
            raise Exception("Failed to submit job, error was:\n%s" % cmd_out.stderr)
        external_id = parse_external_id(cmd_out.stdout.strip())
        if not external_id:
            message_template = (
                "Failed to obtain external id for job_id %s and submission_command %s"
            )
            message = message_template % (job_id, submission_command)
            log.warning(message)
            raise Exception("Failed to obtain external id")
        self._register_external_id(job_id, external_id)

    def __native_specification(self, submit_params: Dict[str, str]) -> Optional[str]:
        submit_native_specification = submit_params.get("native_specification")
        # An empty manager specification is a choice too: ignore what the client sends.
        if self.native_specification is None:
            return submit_native_specification
        if submit_native_specification:
            log.warning(IGNORE_SUBMISSION_SPEC_MESSAGE)
        return self.native_specification

    def __get_cli_plugins(self):
        return self.cli_interface.get_plugins(self.shell_params, self.job_params)

    def _kill_external(self, external_id: str) -> None:
        shell, job_interface = self.__get_cli_plugins()
        kill_command = job_interface.delete(external_id)
        shell.execute(kill_command)

    def get_status(self, job_id: str) -> "StateLiteral":
        job_status = super().get_status(job_id)
        if job_status == status.FAILED:
            self.__record_failure_reason(job_id)
        return job_status

    def __record_failure_reason(self, job_id: str) -> None:
        external_id = self._external_id(job_id)
        try:
            shell, job_interface = self.__get_cli_plugins()
            failure_reason_command = job_interface.get_failure_reason(external_id)
            if failure_reason_command is None:
                return
            cmd_out = shell.execute(failure_reason_command)
            self._record_runner_state(
                job_id,
                job_interface.parse_failure_reason(cmd_out.stdout, external_id),
                job_interface.parse_failure_message(cmd_out.stdout, external_id),
            )
        except Exception:
            log.exception("Failed to determine why job %s failed", job_id)

    def _get_status_external(self, external_id: str) -> "StateLiteral":
        shell, job_interface = self.__get_cli_plugins()
        status_command = job_interface.get_single_status(external_id)
        cmd_out = shell.execute(status_command)
        state = job_interface.parse_single_status(cmd_out.stdout.strip(), external_id, shell)
        return cast("StateLiteral", _CLI_STATE_TO_STATUS.get(state, state))
