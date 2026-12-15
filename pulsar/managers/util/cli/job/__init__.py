"""
Abstract base class for cli job plugins.
"""

import shlex
from abc import (
    ABCMeta,
    abstractmethod,
)
from enum import Enum

try:
    from galaxy.model import Job

    job_states = Job.states
except ImportError:

    # Not in Galaxy, map Galaxy job states to Pulsar ones.
    class job_states(str, Enum):  # type: ignore[no-redef]
        RUNNING = "running"
        OK = "complete"
        QUEUED = "queued"
        ERROR = "failed"


def submit_command(executable, native_specification=None):
    """
    Return the start of a submit command line: the executable followed by the
    arguments in native_specification. The arguments are quoted, so that the
    shell running the command passes them on instead of interpreting them.

    >>> submit_command("sbatch")
    'sbatch'
    >>> submit_command("sbatch", "--mem=20G --comment='two words' --chdir=$HOME;ls")
    "sbatch --mem=20G '--comment=two words' '--chdir=$HOME;ls'"
    """
    arguments = shlex.split(native_specification or "")
    return " ".join([executable, *(shlex.quote(argument) for argument in arguments)])


class BaseJobExec(metaclass=ABCMeta):
    def __init__(self, **params):
        """
        Constructor for CLI job executor.
        """
        self.params = params.copy()

    def job_script_kwargs(self, ofile, efile, job_name):
        """Return extra keyword argument for consumption by job script
        module.
        """
        return {}

    @abstractmethod
    def submit(self, script_file, native_specification=None):
        """
        Given specified script_file path, yield command to submit it
        to external job manager. native_specification holds additional
        arguments for that command, see submit_command.
        """

    @abstractmethod
    def delete(self, job_id):
        """
        Given job id, return command to stop execution or dequeue specified
        job.
        """

    @abstractmethod
    def get_status(self, job_ids=None):
        """
        Return command to get statuses of specified job ids.
        """

    @abstractmethod
    def get_single_status(self, job_id):
        """
        Return command to get the status of a single, specified job.
        """

    @abstractmethod
    def parse_status(self, status, job_ids):
        """
        Parse the statuses of output from get_status command.
        """

    @abstractmethod
    def parse_single_status(self, status, job_id, shell):
        """
        Parse the status of output from get_single_status command.
        """

    def get_failure_reason(self, job_id):
        """
        Return the failure reason for the given job_id.
        """
        return None

    def parse_failure_reason(self, reason, job_id):
        """
        Parses the failure reason, assigning it against a
        """
        return None

    def parse_failure_message(self, reason, job_id):
        """
        Parses details for the user out of the failure reason, if there are any.
        """
        return None


__all__ = (
    "BaseJobExec",
    "job_states",
    "submit_command",
)
