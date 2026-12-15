import contextlib
import datetime as dt
import os
import threading
import time
from functools import partial
from typing import (
    Any,
    Callable,
    cast,
    Dict,
    Generator,
    List,
    Optional,
    Tuple,
    TYPE_CHECKING,
)

from typing_extensions import Literal

try:
    # If galaxy-lib or Galaxy 19.05 present.
    from galaxy.tools.deps.dependencies import DependenciesDescription
except ImportError:
    # If galaxy-tool-util or Galaxy 19.09 present.
    from galaxy.tool_util.deps.dependencies import DependenciesDescription

import logging

from pulsar.client.transport.transient import is_transient_http_error
from pulsar.client.util import (
    DEFAULT_OUTPUT_COLLECTION_RETRIES,
    filter_destination_params,
)
from pulsar.managers import (
    ManagerProxy,
    status,
)
from pulsar.managers.live_output import (
    DEFAULT_CHUNK_SIZE as DEFAULT_STDOUT_CHUNK_SIZE,
    DEFAULT_INTERVAL as DEFAULT_STDOUT_INTERVAL,
    DEFAULT_TIMEOUT as DEFAULT_STDOUT_TIMEOUT,
    LiveOutputReporter,
    load_state as load_live_output_state,
)
from pulsar.managers.util import runner_states
from pulsar.managers.util.retry import RetryActionExecutor
from .staging import (
    postprocess,
    preprocess,
)
from .staging.failure import StagingFailure
from .staging.gate import (
    DEFAULT_PAUSE_FILE_NAME,
    DEFAULT_PROBE_INTERVAL,
    StagingGate,
    StagingInterrupted,
)

if TYPE_CHECKING:
    from pulsar.managers.base import (
        BaseManager,
        JobDirectory,
    )
    from pulsar.managers.status import StateLiteral

log = logging.getLogger(__name__)

DEFAULT_DO_MONITOR = False

DECACTIVATE_FAILED_MESSAGE = (
    "Failed to deactivate job with job id %s. May cause problems on next Pulsar start."
)
ACTIVATE_FAILED_MESSAGE = "Failed to activate job with job id %s. This job may not recover properly upon Pulsar restart."

JOB_FILE_FINAL_STATUS = "final_status"
JOB_FILE_POSTPROCESSED = "postprocessed"
# Recorded when postprocessing could not stage a job's outputs, before it is marked done.
JOB_FILE_POSTPROCESSING_FAILED = "postprocessing_failed"
JOB_FILE_PREPROCESSED = "preprocessed"
JOB_FILE_PREPROCESSING_FAILED = "preprocessing_failed"
JOB_METADATA_RUNNING = "running"

# LOST is excluded because it can be transient while external job IDs are
# being recovered; treating it as terminal could discard recoverable jobs.
TERMINAL_STATUSES = (status.COMPLETE, status.CANCELLED, status.FAILED)

# Stage outputs before reporting completion or failure to the client.
POSTPROCESSED_STATUSES = (status.COMPLETE, status.FAILED)

ACTIVE_STATUS_PREPROCESSING = "preprocessing"
ACTIVE_STATUS_LAUNCHED = "launched"
ACTIVE_STATUS_POSTPROCESSING = "postprocessing"

# Directory each active status is tracked in. The older two names are kept so
# an upgraded Pulsar still recovers jobs a previous version indexed.
ACTIVE_STATUS_DIRECTORIES = {
    ACTIVE_STATUS_LAUNCHED: "active-jobs",
    ACTIVE_STATUS_PREPROCESSING: "preprocessing-jobs",
    ACTIVE_STATUS_POSTPROCESSING: "postprocessing-jobs",
}

DEFAULT_MIN_POLLING_INTERVAL = 0.5
DEFAULT_SEND_STDOUT = False

# Seconds between checks, by a job queued for a staging slot, of whether it should stop waiting.
DEFAULT_STAGING_SLOT_POLL_INTERVAL = 5.0


class StatefulManagerProxy(ManagerProxy):
    """ """

    def __init__(self, manager, **manager_options):
        super().__init__(manager)
        min_polling_interval = float(
            manager_options.get("min_polling_interval", DEFAULT_MIN_POLLING_INTERVAL)
        )
        preprocess_retry_action_kwds = filter_destination_params(
            manager_options, "preprocess_action_"
        )
        postprocess_retry_action_kwds = filter_destination_params(
            manager_options, "postprocess_action_"
        )
        self.__slot_poll_interval = float(
            manager_options.get("staging_slot_poll_interval", DEFAULT_STAGING_SLOT_POLL_INTERVAL)
        )
        self.__staging_gate = _staging_gate(manager, manager_options, self.__slot_poll_interval)
        for retry_action_kwds in (preprocess_retry_action_kwds, postprocess_retry_action_kwds):
            retry_action_kwds.setdefault("should_retry", is_transient_http_error)
            retry_action_kwds["gate"] = self.__staging_gate
        self.__preprocess_action_executor = RetryActionExecutor(
            **preprocess_retry_action_kwds
        )
        self.__postprocess_action_executor = RetryActionExecutor(
            **postprocess_retry_action_kwds
        )
        _warn_if_retries_end_before_the_circuit_opens(
            self.__staging_gate,
            preprocess=self.__preprocess_action_executor,
            postprocess=self.__postprocess_action_executor,
        )
        self.__preprocess_slots = _staging_slots(manager_options, "preprocess_max_concurrent")
        self.__postprocess_slots = _staging_slots(manager_options, "postprocess_max_concurrent")
        self.__output_collection_retries = _output_collection_retries(manager_options)
        self.min_polling_interval = dt.timedelta(0, min_polling_interval)
        self.active_jobs = ActiveJobs.from_manager(manager)
        self.__state_change_callback = self._default_status_change_callback
        self.__monitor = None
        self.send_stdout = bool(
            manager_options.get("send_stdout_update", DEFAULT_SEND_STDOUT)
        )
        self._live_output: Optional[LiveOutputReporter] = None
        if self.send_stdout:
            self._live_output = LiveOutputReporter(
                manager,
                interval=float(
                    manager_options.get("stdout_update_interval", DEFAULT_STDOUT_INTERVAL)
                ),
                timeout=float(
                    manager_options.get("stdout_update_timeout", DEFAULT_STDOUT_TIMEOUT)
                ),
                chunk_size=int(
                    manager_options.get("stdout_update_chunk_size", DEFAULT_STDOUT_CHUNK_SIZE)
                ),
                maximum_stream_size=getattr(manager, "maximum_stream_size", -1),
                name=manager.name,
            )

    def set_state_change_callback(
        self,
        state_change_callback: Callable[[str, str], None],
        start_monitor: bool = True,
    ) -> None:
        """Bind status publishing, optionally deferring monitor startup."""
        self.__state_change_callback = state_change_callback
        if start_monitor:
            self.start_monitor()

    def start_monitor(self) -> None:
        """Start status polling once, after persisted jobs are recovered."""
        if self.__monitor is None:
            self.__monitor = ManagerMonitor(self)

    def _default_status_change_callback(
        self, status: "StateLiteral", job_id: str
    ) -> None:
        log.info(
            f"Status of job [{job_id}] changed to [{status}]. No callbacks enabled."
        )

    def trigger_state_change_callback(self, job_id: str) -> None:
        proxy_status = self.get_status(job_id)
        log.debug(
            "Triggering state change callback with status %s by request for job_id %s",
            proxy_status,
            job_id,
        )
        self.__state_change_callback(proxy_status, job_id)

    @property
    def name(self) -> str:
        return self._proxied_manager.name

    def is_live_stdout_update(self, job_id: str) -> bool:
        """Whether this job's streams were already delivered to Galaxy.

        Only true once a live update for ``job_id`` has actually been accepted
        by Galaxy. Enabling ``send_stdout_update`` is not enough: if every POST
        failed, the completion status must still carry the streams or the
        output would be lost entirely.
        """
        if not self.send_stdout:
            return False
        try:
            job_directory = self._proxied_manager.job_directory(job_id)
            return load_live_output_state(job_directory)["delivered"]
        except Exception:
            return False

    def setup_job(self, *args, **kwargs) -> str:
        job_id = self._proxied_manager.setup_job(*args, **kwargs)
        return job_id

    def _persist_launch_config(
        self, job_id: str, launch_config: Dict[str, Any]
    ) -> None:
        job_directory = self._proxied_manager.job_directory(job_id)
        job_directory.store_metadata("launch_config", launch_config)

    def touch_outputs(self, job_id: str, touch_outputs: List[str]) -> None:
        job_directory = self._proxied_manager.job_directory(job_id)
        for name in touch_outputs:
            path = job_directory.calculate_path(name, "output")
            with contextlib.closing(job_directory.open_file(path, mode="a")):
                pass

    def preprocess_and_launch(self, job_id: str, launch_config: Dict[str, Any]) -> None:
        self._persist_launch_config(job_id, launch_config)
        requires_preprocessing = launch_config.get("remote_staging") and launch_config[
            "remote_staging"
        ].get("setup")
        if requires_preprocessing:
            self.active_jobs.activate_job(
                job_id, active_status=ACTIVE_STATUS_PREPROCESSING
            )
            self._launch_prepreprocessing_thread(job_id, launch_config)
        else:
            with self._handling_of_preprocessing_state(job_id, launch_config):
                pass

    def _launch_prepreprocessing_thread(
        self, job_id: str, launch_config: Dict[str, Any]
    ) -> None:
        def do_preprocess():
            with self._handling_of_preprocessing_state(job_id, launch_config):
                job_directory = self._proxied_manager.job_directory(job_id)
                was_cancelled = partial(self._proxied_manager._was_cancelled, job_id)
                staging_config = launch_config.get("remote_staging", {})
                # TODO: swap out for a generic "job_extra_params"
                if (
                    "action_mapper" in staging_config and
                    "ssh_key" in staging_config["action_mapper"] and
                    "setup" in staging_config
                ):
                    for action in staging_config["setup"]:
                        action["action"].update(
                            ssh_key=staging_config["action_mapper"]["ssh_key"]
                        )
                setup_config = staging_config.get("setup", [])
                with _staging_slot(
                    self.__preprocess_slots, "preprocess", job_id, self.__staging_gate, was_cancelled, self.__slot_poll_interval
                ):
                    preprocess(
                        job_directory,
                        setup_config,
                        self.__preprocess_action_executor,
                        was_cancelled,
                        object_store=self.object_store,
                    )
                self.active_jobs.deactivate_job(
                    job_id, active_status=ACTIVE_STATUS_PREPROCESSING
                )

        new_thread_for_job(self, "preprocess", job_id, do_preprocess, daemon=False)

    @contextlib.contextmanager
    def _handling_of_preprocessing_state(
        self, job_id, launch_config: Dict[str, Any]
    ) -> Generator[None, None, None]:
        job_directory = self._proxied_manager.job_directory(job_id)
        try:
            yield
            if self._proxied_manager._was_cancelled(job_id):
                log.info("Exiting job launch, job is cancelled")
                return
            launch_kwds = {}
            if launch_config.get("dependencies_description"):
                dependencies_description = DependenciesDescription.from_dict(
                    launch_config["dependencies_description"]
                )
                launch_kwds["dependencies_description"] = dependencies_description
            for kwd in ["submit_params", "setup_params", "env"]:
                if kwd in launch_config:
                    launch_kwds[kwd] = launch_config[kwd]

            self._proxied_manager.launch(
                job_id, launch_config["command_line"], **launch_kwds
            )
            with job_directory.lock("status"):
                job_directory.store_metadata(JOB_FILE_PREPROCESSED, True)
            self.active_jobs.activate_job(job_id)
        except StagingInterrupted:
            # Must not launch, and stays indexed so recovery stages it after the restart.
            log.info("Pulsar is shutting down, leaving job %s to preprocess on restart", job_id)
        except Exception as e:
            staging_failure = isinstance(e, StagingFailure)
            if staging_failure:
                # Galaxy shows the user why from the runner state. The original error, which can
                # name the staging URL and its job key, stays chained to it, for Pulsar's log.
                self.__record_staging_failure(job_id, runner_states.INPUT_STAGING_FAILED, str(e))
            with job_directory.lock("status"):
                job_directory.store_metadata(JOB_FILE_PREPROCESSING_FAILED, True)
                job_directory.store_metadata("return_code", 1)
                if not staging_failure:
                    # Output of what runs the job, so the job's stderr, not the tool's.
                    with self._proxied_manager._open_job_standard_error(job_id) as job_stderr:
                        job_stderr.write(str(e))
            # Before Galaxy hears of the failure: a job still listed as preprocessing looks
            # like a duplicate setup message, so its resubmission would be dropped.
            self.active_jobs.deactivate_job(job_id, active_status=ACTIVE_STATUS_PREPROCESSING)
            self.__state_change_callback(status.FAILED, job_id)
            log.exception("Failed job preprocessing for job %s:", job_id)

    def __record_staging_failure(self, job_id: str, runner_state: str, message: str) -> None:
        """Tell Galaxy why the job failed, unless the job already recorded another reason.

        Only a retried postprocessing attempt finds a state already recorded today, and
        that is the same state, so its message is replaced with the latest attempt's.
        No manager records a reason for a job that completed, but one that did would
        know more about the failure than a staging error, so a different state is kept.
        """
        try:
            recorded = self._proxied_manager.runner_state(job_id)
            if not recorded or recorded == runner_state:
                self._proxied_manager._record_runner_state(job_id, runner_state, message)
        except Exception:
            log.exception("Failed to record runner state %s for job %s", runner_state, job_id)

    def __clear_output_staging_failure(self, job_id: str) -> None:
        """Forget an earlier attempt's failure to stage outputs, once a later attempt staged them."""
        try:
            if self._proxied_manager.runner_state(job_id) == runner_states.OUTPUT_STAGING_FAILED:
                self._proxied_manager._clear_runner_state(job_id)
        except Exception:
            log.exception("Failed to clear runner state for job %s", job_id)

    def handle_failure_before_launch(self, job_id: str) -> None:
        self.__state_change_callback(status.FAILED, job_id)

    def _watch_live_output(self, job_id: str) -> None:
        if self._live_output is None:
            return
        try:
            self._live_output.watch(job_id)
        except Exception:
            log.exception("Failed to start live output updates for job %s", job_id)

    def _finish_live_output(self, job_id: str) -> None:
        if self._live_output is None:
            return
        try:
            self._live_output.finish(job_id)
        except Exception:
            log.exception("Failed to finish live output updates for job %s", job_id)

    def get_status(self, job_id: str) -> "StateLiteral":
        """Compute status used proxied manager and handle state transitions
        and track additional state information needed.
        """
        job_directory = self._proxied_manager.job_directory(job_id)
        if not job_directory.exists():
            return cast("StateLiteral", status.LOST)

        with job_directory.lock("status"):
            proxy_status, state_change = self.__proxy_status(job_directory, job_id)
            if state_change == "to_running":
                # Under the status lock, so no other get_status call can see
                # the job complete (and finish its live output) before this.
                self._watch_live_output(job_id)

        if state_change == "to_complete":
            self.__handle_terminal_status(job_id, proxy_status)
        elif state_change == "to_preprocessing_failed":
            # The launch failure callback was already sent during preprocessing.
            self.__deactivate(job_id)
        elif state_change == "to_running":
            self.__state_change_callback(status.RUNNING, job_id)
        return self.__status(job_directory, proxy_status)

    def __proxy_status(
        self, job_directory: "JobDirectory", job_id: str
    ) -> Tuple[
        "StateLiteral",
        Optional[Literal["to_complete", "to_preprocessing_failed", "to_running"]],
    ]:
        """Determine state with proxied job manager and if this job needs
        to be marked as deactivated (this occurs when job first returns a
        complete status from proxy.
        """
        state_change: Optional[
            Literal["to_complete", "to_preprocessing_failed", "to_running"]
        ] = None
        if job_directory.has_metadata(JOB_FILE_PREPROCESSING_FAILED):
            proxy_status = cast("StateLiteral", status.FAILED)
            if not job_directory.has_metadata(JOB_FILE_FINAL_STATUS):
                job_directory.store_metadata(JOB_FILE_FINAL_STATUS, proxy_status)
                state_change = "to_preprocessing_failed"
        elif not job_directory.has_metadata(JOB_FILE_PREPROCESSED):
            # A job cancelled before launch never gets the marker, and clients poll until told.
            cancelled = self._proxied_manager._was_cancelled(job_id)
            proxy_status = cast("StateLiteral", status.CANCELLED if cancelled else status.PREPROCESSING)
        elif job_directory.has_metadata(JOB_FILE_FINAL_STATUS):
            proxy_status = cast(
                "StateLiteral", job_directory.load_metadata(JOB_FILE_FINAL_STATUS)
            )
        else:
            proxy_status = self._proxied_manager.get_status(job_id)
            if proxy_status == status.RUNNING:
                if not job_directory.has_metadata(JOB_METADATA_RUNNING):
                    job_directory.store_metadata(JOB_METADATA_RUNNING, True)
                    state_change = "to_running"
            elif proxy_status in TERMINAL_STATUSES:
                job_directory.store_metadata(JOB_FILE_FINAL_STATUS, proxy_status)
                state_change = "to_complete"
        return proxy_status, state_change

    def __status(
        self, job_directory: "JobDirectory", proxy_status: "StateLiteral"
    ) -> "StateLiteral":
        """Use proxied manager's status to compute the real
        (stateful) status of job.
        """
        if proxy_status in POSTPROCESSED_STATUSES:
            if self.__postprocessing_pending(job_directory):
                return cast("StateLiteral", status.POSTPROCESSING)
            if job_directory.has_metadata(JOB_FILE_POSTPROCESSING_FAILED):
                return cast("StateLiteral", status.FAILED)
        return proxy_status

    def __postprocessing_pending(self, job_directory: "JobDirectory") -> bool:
        if job_directory.has_metadata(JOB_FILE_POSTPROCESSED):
            return False
        # Preprocessing failures never launch and have no outputs to stage.
        return not job_directory.has_metadata(JOB_FILE_PREPROCESSING_FAILED)

    def __handle_terminal_status(self, job_id: str, proxy_status: "StateLiteral") -> None:
        needs_postprocessing = proxy_status in POSTPROCESSED_STATUSES
        if needs_postprocessing:
            # Indexed before the job leaves the launched index, never after, so
            # a Pulsar killed at any instant finds it in one of them. Otherwise
            # all of postprocessing is a window where it is in neither.
            self.active_jobs.activate_job(
                job_id, active_status=ACTIVE_STATUS_POSTPROCESSING
            )
        self.__deactivate(job_id)
        if needs_postprocessing:
            # Postprocessing stages outputs before sending the terminal callback.
            self.__handle_postprocessing(job_id, proxy_status)
        elif self._live_output is not None:
            self._live_output.forget(job_id)

    def __deactivate(self, job_id: str) -> None:
        self.active_jobs.deactivate_job(job_id)
        deactivate_method = getattr(self._proxied_manager, "_deactivate_job", None)
        if deactivate_method:
            try:
                deactivate_method(job_id)
            except Exception:
                log.exception(
                    "Failed to deactivate via proxied manager job %s" % job_id
                )

    def __handle_postprocessing(
        self, job_id: str, terminal_status: "StateLiteral"
    ) -> None:
        def do_postprocess():
            postprocess_success = False
            failure: Optional[Exception] = None
            job_directory = self._proxied_manager.job_directory(job_id)
            was_cancelled = partial(self._proxied_manager._was_cancelled, job_id)
            try:
                self._finish_live_output(job_id)
                with _staging_slot(
                    self.__postprocess_slots, "postprocess", job_id, self.__staging_gate, was_cancelled, self.__slot_poll_interval
                ):
                    output_collection_retries = self.__output_collection_retries
                    if _tool_failed(self._proxied_manager, job_id):
                        # Missing outputs are expected; don't wait for NFS to show them.
                        output_collection_retries = 0
                    postprocess(
                        job_directory,
                        self.__postprocess_action_executor,
                        was_cancelled,
                        output_collection_retries=output_collection_retries,
                    )
                postprocess_success = True
            except StagingInterrupted:
                # No outcome to record: the job stays indexed and recovery stages it after the restart.
                log.info("Pulsar is shutting down, leaving job %s to postprocess on restart", job_id)
                return
            except Exception as e:
                failure = e
                log.exception("Failed to postprocess results for job id %s" % job_id)
            if postprocess_success:
                self.__clear_output_staging_failure(job_id)
            elif terminal_status == status.COMPLETE:
                # A job that failed to run failed for that reason, whether or not its outputs staged.
                # Never another error's text, which can name a staging URL and its job key.
                message = str(failure) if isinstance(failure, StagingFailure) else "Failed to transfer job outputs"
                self.__record_staging_failure(job_id, runner_states.OUTPUT_STAGING_FAILED, message)
            outcome_persisted = False
            try:
                # Recorded, like the runner state above, before postprocessing is marked done, so
                # a client polling for status never sees the job complete when its outputs could
                # not be staged.
                if postprocess_success:
                    job_directory.remove_metadata(JOB_FILE_POSTPROCESSING_FAILED)
                else:
                    job_directory.store_metadata(JOB_FILE_POSTPROCESSING_FAILED, True)
                job_directory.write_file(JOB_FILE_POSTPROCESSED, "")
                outcome_persisted = True
            except Exception:
                log.exception("Failed to persist postprocessing outcome for job id %s", job_id)
                postprocess_success = False
            try:
                final_status = terminal_status if postprocess_success else status.FAILED
                if job_directory.has_metadata(JOB_FILE_PREPROCESSING_FAILED):
                    final_status = status.FAILED
                self.__state_change_callback(final_status, job_id)
            finally:
                # Keep recovery possible if the outcome could not be persisted.
                # Otherwise clear after the callback, so a crash here costs a
                # duplicate terminal message rather than a job.
                if outcome_persisted:
                    self.active_jobs.deactivate_job(
                        job_id, active_status=ACTIVE_STATUS_POSTPROCESSING
                    )

        new_thread_for_job(self, "postprocess", job_id, do_postprocess, daemon=False)

    def kill(self, job_id: str) -> None:
        # Recorded after the proxied kill, which skips a launched job it already sees as cancelled.
        super().kill(job_id)
        job_directory = self._proxied_manager.job_directory(job_id)
        if not job_directory.has_metadata(JOB_FILE_PREPROCESSED):
            # Not every manager records a cancel for a job it has not launched yet,
            # and without one the job would still stage its inputs and launch.
            self._proxied_manager._record_cancel(job_id)

    def shutdown(self, timeout: Optional[float] = None) -> None:
        self.__staging_gate.stop()
        if self.__monitor:
            try:
                self.__monitor.shutdown(timeout)
            except Exception:
                log.exception(
                    "Failed to shutdown job monitor for manager %s" % self.name
                )
        if self._live_output is not None:
            self._live_output.shutdown(timeout)
        super().shutdown(timeout)

    def recover_active_jobs(self) -> None:
        unqueue_preprocessing_ids = []
        for job_id in self.active_jobs.active_job_ids(
            active_status=ACTIVE_STATUS_PREPROCESSING
        ):
            job_directory = self._proxied_manager.job_directory(job_id)
            if not job_directory.has_metadata("launch_config"):
                log.warning(
                    "Failed to find launch parameters for job scheduled to prepreprocess [%s]"
                    % job_id
                )
                unqueue_preprocessing_ids.append(job_id)
            elif job_directory.has_metadata(JOB_FILE_PREPROCESSED):
                log.warning(
                    "Job scheduled to prepreprocess [%s] already preprocessed, skipping"
                    % job_id
                )
                unqueue_preprocessing_ids.append(job_id)
            elif job_directory.has_metadata(JOB_FILE_PREPROCESSING_FAILED):
                log.warning(
                    "Job scheduled to prepreprocess [%s] previously failed preprocessing, skipping"
                    % job_id
                )
                unqueue_preprocessing_ids.append(job_id)
            else:
                launch_config = job_directory.load_metadata("launch_config")
                self._launch_prepreprocessing_thread(job_id, launch_config)

        for unqueue_preprocessing_id in unqueue_preprocessing_ids:
            self.active_jobs.deactivate_job(
                unqueue_preprocessing_id, active_status=ACTIVE_STATUS_PREPROCESSING
            )

        for job_id in self.active_jobs.active_job_ids(
            active_status=ACTIVE_STATUS_POSTPROCESSING
        ):
            self.__recover_postprocessing(job_id)

        # A terminal status on disk means the job is finished running, whatever
        # index it is in - it can still be in the launched one if the kill
        # landed either side of the postprocessing index write. Handing it to
        # the runner's recovery below would re-run the tool.
        for job_id in self.active_jobs.active_job_ids(
            active_status=ACTIVE_STATUS_LAUNCHED
        ):
            job_directory = self._proxied_manager.job_directory(job_id)
            if job_directory.has_metadata(JOB_FILE_FINAL_STATUS):
                self.__recover_postprocessing(job_id)

        recover_method = getattr(self._proxied_manager, "_recover_active_job", None)
        if recover_method is not None:
            for job_id in self.active_jobs.active_job_ids(
                active_status=ACTIVE_STATUS_LAUNCHED
            ):
                try:
                    recover_method(job_id)
                except Exception:
                    log.exception("Failed to recover active job %s" % job_id)
                    self.__handle_recovery_problem(job_id)

        self.__recover_live_output()

    def __recover_live_output(self) -> None:
        """Resume live output for jobs that were running before a restart.

        The ``to_running`` transition only fires once per job, so without this
        jobs already running when Pulsar restarts would get no more updates.
        """
        if self._live_output is None:
            return
        for job_id in self.active_jobs.active_job_ids(
            active_status=ACTIVE_STATUS_LAUNCHED
        ):
            job_directory = self._proxied_manager.job_directory(job_id)
            if job_directory.has_metadata(JOB_METADATA_RUNNING) and not job_directory.has_metadata(
                JOB_FILE_FINAL_STATUS
            ):
                self._watch_live_output(job_id)

    def __recover_postprocessing(self, job_id: str) -> None:
        """Resume a job interrupted after it reached a terminal status."""
        job_directory = self._proxied_manager.job_directory(job_id)
        # What __handle_terminal_status would have done, and before anything
        # else reads the launched index - a leftover entry re-runs the job and
        # leaves the monitor polling it forever.
        self.__deactivate(job_id)
        if not job_directory.has_metadata(JOB_FILE_FINAL_STATUS):
            log.warning(
                "Job scheduled to postprocess [%s] has no final status, skipping"
                % job_id
            )
            self.active_jobs.deactivate_job(
                job_id, active_status=ACTIVE_STATUS_POSTPROCESSING
            )
            return
        terminal_status = job_directory.load_metadata(JOB_FILE_FINAL_STATUS)
        if terminal_status not in POSTPROCESSED_STATUSES:
            # Cancellation stages nothing and needs no callback.
            self.active_jobs.deactivate_job(
                job_id, active_status=ACTIVE_STATUS_POSTPROCESSING
            )
            return
        log.info(
            "Job [%s] was interrupted while postprocessing, staging outputs again"
            % job_id
        )
        # Unconditional: the ``postprocessed`` marker is written even when
        # staging out failed, so it cannot say whether the outputs arrived.
        self.__handle_postprocessing(job_id, terminal_status)

    def __handle_recovery_problem(self, job_id: str) -> None:
        # Make sure we tell the client we have lost this job.
        self.active_jobs.deactivate_job(job_id)
        self.__state_change_callback(status.LOST, job_id)


class ActiveJobs:
    """Keeps track of active jobs (those that are not yet "complete").
    Current implementation is file based, but could easily be made
    database-based instead.

    TODO: Keep jobs in memory after initial load so don't need to repeatedly
    hit disk to recover this information.
    """

    @staticmethod
    def from_manager(manager: "BaseManager"):
        persistence_directory = manager.persistence_directory
        manager_name = manager.name
        return ActiveJobs(manager_name, persistence_directory)

    def __init__(self, manager_name: str, persistence_directory: Optional[str]) -> None:
        self._active_job_directories: Dict[str, Optional[str]] = {}
        for active_status, directory_name in ACTIVE_STATUS_DIRECTORIES.items():
            directory = None
            if persistence_directory:
                directory = os.path.join(
                    persistence_directory, "%s-%s" % (manager_name, directory_name)
                )
                if not os.path.exists(directory):
                    os.makedirs(directory)
            self._active_job_directories[active_status] = directory

    def active_job_ids(self, active_status: str = ACTIVE_STATUS_LAUNCHED) -> List[str]:
        job_ids = []
        target_directory = self._active_job_directory(active_status)
        if target_directory:
            job_ids = os.listdir(target_directory)
        return job_ids

    def activate_job(self, job_id: str, active_status=ACTIVE_STATUS_LAUNCHED) -> None:
        if self._active_job_directory(active_status):
            path = self._active_job_file(job_id, active_status=active_status)
            try:
                open(path, "w").close()
            except Exception:
                log.warning(ACTIVATE_FAILED_MESSAGE % job_id)

    def deactivate_job(self, job_id: str, active_status=ACTIVE_STATUS_LAUNCHED) -> None:
        if self._active_job_directory(active_status):
            path = self._active_job_file(job_id, active_status=active_status)
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    log.warning(DECACTIVATE_FAILED_MESSAGE % job_id)

    def _active_job_directory(self, active_status: str) -> Optional[str]:
        if active_status not in self._active_job_directories:
            raise Exception("Unknown active state encountered [%s]" % active_status)
        return self._active_job_directories[active_status]

    def _active_job_file(
        self, job_id: str, active_status: str = ACTIVE_STATUS_LAUNCHED
    ) -> str:
        active_job_directory = self._active_job_directory(active_status)
        assert active_job_directory
        return os.path.join(active_job_directory, job_id)


class ManagerMonitor:
    """Monitors active jobs of a StatefulManagerProxy."""

    def __init__(self, stateful_manager: StatefulManagerProxy):
        self.stateful_manager = stateful_manager
        self.active = True
        thread = new_thread_for_manager(
            self.stateful_manager, "[action=monitor]", self._run, True
        )
        self.thread = thread

    def shutdown(self, timeout: Optional[float] = None) -> None:
        self.active = False
        self.thread.join(timeout)
        if self.thread.is_alive():
            log.warning("Failed to join monitor thread [%s]" % self.thread)

    def _run(self) -> None:
        """Main loop, repeatedly checking active jobs of stateful manager."""
        while self.active:
            try:
                self._monitor_active_jobs()
            except Exception:
                log.exception("Failure in stateful manager monitor step.")
                # This should hopefully be a rare event.
                # Let's not hammer the system with job lookups
                time.sleep(1)

    def _monitor_active_jobs(self) -> None:
        active_job_ids = self.stateful_manager.active_jobs.active_job_ids()
        iteration_start = dt.datetime.now()
        for active_job_id in active_job_ids:
            try:
                self._check_active_job_status(active_job_id)
            except Exception:
                log.exception(
                    "Failed checking active job status for job_id %s" % active_job_id
                )
        iteration_end = dt.datetime.now()
        iteration_length = iteration_end - iteration_start

        if iteration_length < self.stateful_manager.min_polling_interval:
            to_sleep = self.stateful_manager.min_polling_interval - iteration_length
            microseconds = to_sleep.microseconds + (
                to_sleep.seconds + to_sleep.days * 24 * 3600
            ) * (10**6)
            total_seconds = microseconds / (10**6)
            time.sleep(total_seconds)

    def _check_active_job_status(self, active_job_id: str) -> None:
        # Manager itself will handle state transitions when status changes,
        # just need to poll get_status
        self.stateful_manager.get_status(active_job_id)


def _tool_failed(manager, job_id: str) -> bool:
    """True only for a recorded non-zero exit code; a missing one may just be NFS lag."""
    try:
        return_code = manager.return_code(job_id)
    except Exception:
        return False
    return isinstance(return_code, int) and return_code != 0


def _output_collection_retries(manager_options: Dict[str, Any]) -> int:
    value = manager_options.get("output_collection_retries", DEFAULT_OUTPUT_COLLECTION_RETRIES)
    retries = int(value)
    if retries < 0:
        raise ValueError(f"output_collection_retries must be 0 or more, not {value!r}")
    return retries


def _staging_gate(
    manager: "BaseManager", manager_options: Dict[str, Any], poll_interval: float
) -> StagingGate:
    pause_file = manager_options.get("staging_pause_file")
    if pause_file is None and manager.persistence_directory:
        pause_file = os.path.join(manager.persistence_directory, DEFAULT_PAUSE_FILE_NAME)
    failure_threshold = manager_options.get("staging_circuit_failures")
    return StagingGate(
        pause_file=pause_file,
        failure_threshold=None if failure_threshold is None else int(failure_threshold),
        probe_interval=float(
            manager_options.get("staging_circuit_probe_interval", DEFAULT_PROBE_INTERVAL)
        ),
        poll_interval=poll_interval,
    )


def _warn_if_retries_end_before_the_circuit_opens(
    gate: StagingGate, **executors: RetryActionExecutor
) -> None:
    """Failures before the circuit opens spend retries; a job alone needs enough to open it."""
    threshold = gate.failure_threshold
    if threshold is None:
        return
    for phase, executor in executors.items():
        # None retries forever, and a negative number not at all.
        if executor.max_retries is not None and max(executor.max_retries, 0) < threshold - 1:
            log.warning(
                "%s_action_max_retries is %s, so a job staging alone fails before "
                "staging_circuit_failures (%s) failures open the circuit; set it to 0 "
                "(retry forever) or at least %s",
                phase,
                executor.max_retries,
                threshold,
                threshold - 1,
            )


def _staging_slots(
    manager_options: Dict[str, Any], option: str
) -> Optional[threading.BoundedSemaphore]:
    """Build the semaphore for a ``*_max_concurrent`` option; unset is unlimited."""
    value = manager_options.get(option)
    if value is None:
        return None
    max_concurrent = int(value)
    if max_concurrent < 1:
        # 0 elsewhere means "run nothing" (num_concurrent_jobs), so don't guess.
        raise ValueError(f"{option} must be at least 1, or unset for no limit, not {value!r}")
    return threading.BoundedSemaphore(max_concurrent)


@contextlib.contextmanager
def _staging_slot(
    slots: Optional[threading.BoundedSemaphore],
    action: str,
    job_id: str,
    gate: StagingGate,
    was_cancelled: Callable[[], Optional[bool]],
    poll_interval: float,
) -> Generator[None, None, None]:
    """Hold a staging slot for the duration of a job's transfers.

    Every job still gets its own thread, so queued jobs stay tracked as
    preprocessing/postprocessing; only the transfers themselves wait.

    A cancelled job stops queueing and enters the block without a slot, since
    staging transfers nothing once the job is cancelled. Once ``gate`` stops for a shutdown, raises
    :class:`StagingInterrupted` instead of letting a queued job start.
    """
    if slots is None:
        yield
        return

    acquired = slots.acquire(blocking=False)
    if not acquired:
        log.info("[action=%s]-[job=%s] waiting for a staging slot", action, job_id)
    while not acquired and not gate.stopping() and not was_cancelled():
        acquired = slots.acquire(timeout=poll_interval)
    try:
        if gate.stopping():
            raise StagingInterrupted()
        yield
    finally:
        if acquired:
            slots.release()


def new_thread_for_job(
    manager: StatefulManagerProxy,
    action: str,
    job_id: str,
    target: Callable[[], None],
    daemon: bool,
) -> threading.Thread:
    name = f"[action={action}]-[job={job_id}]"
    return new_thread_for_manager(manager, name, target, daemon)


def new_thread_for_manager(
    manager: StatefulManagerProxy, name: str, target: Callable[[], None], daemon: bool
) -> threading.Thread:
    thread_name = f"[manager={manager.name}]-{name}"
    thread = threading.Thread(name=thread_name, target=target)
    thread.daemon = daemon
    thread.start()
    return thread


__all__ = ("StatefulManagerProxy",)
