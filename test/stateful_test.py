"""Tests for terminal status handling in :class:`StatefulManagerProxy`."""
import logging
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from shutil import rmtree
from unittest import mock

import pytest
import requests

from pulsar import manager_endpoint_util
from pulsar.client import (
    action_mapper,
    util as client_util,
)
from pulsar.managers import (
    stateful,
    status,
)
from pulsar.managers.queued import QueueManager
from pulsar.managers.staging import pre as staging_pre
from pulsar.managers.staging.failure import output_staging_failure
from pulsar.managers.stateful import StatefulManagerProxy
from .test_utils import (
    minimal_app_for_managers,
    temp_directory,
    wait_for,
)

TEST_JOB_ID = "4"
# An empty staging config exercises postprocessing without external transfers.
TEST_LAUNCH_CONFIG = {"command_line": "true", "remote_staging": {}}
# A non-empty setup list routes the job through the preprocessing thread.
FAST_POLLING = {"staging_slot_poll_interval": .01}
STAGING_LAUNCH_CONFIG = {
    "command_line": "true",
    "remote_staging": {"setup": [{"name": "input1", "type": "input", "action": {}}]},
}
# Galaxy's job files API takes the job key in the query string of every staging URL.
JOB_KEY = "0123456789abcdef"
FILES_ENDPOINT = f"https://galaxy.example.org/api/jobs/1/files?job_key={JOB_KEY}"


def _input_staging_launch_config():
    """Stage one input through Galaxy's job files API.

    A new config for each use: staging pops ``path`` from the action, so a shared one
    would fail every later test's staging with a ``KeyError``.
    """
    return {
        "command_line": "true",
        "remote_staging": {
            "setup": [
                {
                    "name": "dataset_1.dat",
                    "type": "input",
                    "action": {
                        "action_type": "remote_transfer",
                        "path": "/galaxy/files/dataset_1.dat",
                        "source": {"path": "/galaxy/files/dataset_1.dat"},
                        "url": f"{FILES_ENDPOINT}&path=%2Fgalaxy%2Ffiles%2Fdataset_1.dat&file_type=input",
                    },
                }
            ],
        },
    }


# Stage one output through Galaxy's job files API.
OUTPUT_STAGING_LAUNCH_CONFIG = {
    "command_line": "true",
    "remote_staging": {
        "action_mapper": {"default_action": "remote_transfer", "files_endpoint": FILES_ENDPOINT},
        "client_outputs": {
            "working_directory": "/galaxy/jobs/1/working",
            "job_directory": "/galaxy/jobs/1",
            "output_files": ["/galaxy/files/dataset_2.dat"],
        },
    },
}


class _ScriptedStatusManager(QueueManager):
    """Runs nothing, reports whatever status the test scripts."""

    def __init__(self, *args, **kwds):
        super().__init__(*args, **kwds)
        self.scripted_status = status.QUEUED
        self.deactivated = []

    def get_status(self, job_id):
        return self.scripted_status

    def _deactivate_job(self, job_id):
        self.deactivated.append(job_id)


class _FailingLaunchManager(_ScriptedStatusManager):
    """Raises during launch."""

    def launch(self, *args, **kwds):
        raise Exception("Test failure launching job")


class _RecordingRecoveryManager(_ScriptedStatusManager):
    """Records which jobs the runner was asked to recover."""

    def __init__(self, *args, **kwds):
        super().__init__(*args, **kwds)
        self.recovered = []

    def _recover_active_job(self, job_id):
        self.recovered.append(job_id)


class _RecoveringStatusManager(_ScriptedStatusManager):
    """Requires recovery to finish before the first status check."""

    def __init__(self, *args, **kwds):
        super().__init__(*args, **kwds)
        self.recovered = False
        self.status_checked = threading.Event()

    def _recover_active_job(self, job_id):
        self.recovered = True

    def get_status(self, job_id):
        assert self.recovered
        self.status_checked.set()
        return super().get_status(job_id)


class _FailingRecoveryManager(_ScriptedStatusManager):
    def _recover_active_job(self, job_id):
        raise Exception("Test recovery failure")


class _RecordingStatefulManagerProxy(StatefulManagerProxy):
    """Records state changes without starting a monitor thread.

    ``set_state_change_callback`` would also build a ``ManagerMonitor``, whose
    polling would race the explicit ``get_status`` calls these tests make.
    """

    def __init__(self, manager, **kwds):
        super().__init__(manager, **kwds)
        self.callbacks = []

    def _default_status_change_callback(self, job_status, job_id):
        self.callbacks.append((job_status, job_id))


def test_failed_status_deactivates_and_notifies():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.FAILED
        # Outputs are staged before the terminal callback.
        with _postprocessing_held() as release:
            assert proxy.get_status(job_id) == status.POSTPROCESSING
            release.set()
        _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.active_jobs.active_job_ids() == []
        assert manager.deactivated == [job_id]
        assert proxy.get_status(job_id) == status.FAILED


def test_lost_status_is_not_terminal():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.LOST
        assert proxy.get_status(job_id) == status.LOST
        # LOST can be transient while an external job ID is being recovered.
        assert proxy.active_jobs.active_job_ids() == [job_id]
        assert manager.deactivated == []
        time.sleep(.1)
        assert proxy.callbacks == []

        manager.scripted_status = status.COMPLETE
        with _postprocessing_held() as release:
            assert proxy.get_status(job_id) == status.POSTPROCESSING
            release.set()
        _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.COMPLETE, job_id)]


def test_complete_status_postprocesses_and_notifies():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.COMPLETE
        with _postprocessing_held() as release:
            assert proxy.get_status(job_id) == status.POSTPROCESSING
            release.set()
        _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.COMPLETE, job_id)]
        assert proxy.active_jobs.active_job_ids() == []
        assert proxy.get_status(job_id) == status.COMPLETE


def test_failed_postprocessing_is_reported_to_clients_polling_for_status():
    # With remote metadata the outputs' metadata still comes back when their files could not
    # be staged; a client told the job completed would accept outputs that were never delivered.
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.COMPLETE
        with _postprocessing_failed():
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.get_status(job_id) == status.FAILED
        _assert_galaxy_told(proxy, job_id, "output_staging_failed", "Failed to transfer output 'dataset_2.dat': OSError")


def test_input_staging_failure_tells_galaxy_why():
    with _proxy() as (proxy, manager), _galaxy_responds(502):
        job_id = _launch_jobs(proxy, _input_staging_launch_config(), 1)[0]
        _join_staging_threads()
        assert proxy.callbacks == [(status.FAILED, job_id)]
        galaxy_status = _assert_galaxy_told(
            proxy, job_id, "input_staging_failed", "Failed to transfer input 'dataset_1.dat': HTTP 502"
        )
        # The runner state carries the reason; the streams do not repeat it.
        assert galaxy_status["job_stderr"] == ""
        assert galaxy_status["stderr"] == ""


def test_job_resubmitted_after_input_staging_failure_is_staged_again():
    # Galaxy's resubmit rule for input_staging_failed sends the job back to the same Pulsar.
    # Over REST or embedded the submission carries no resubmission_count, so Pulsar must
    # not take it for a redelivery of the failed attempt.
    with _proxy() as (proxy, manager):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        with _galaxy_responds(502):
            manager_endpoint_util.submit_job(proxy, {"job_id": job_id, **_input_staging_launch_config()})
            _join_staging_threads()
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.runner_state_message(job_id) == "Failed to transfer input 'dataset_1.dat': HTTP 502"
        assert _preprocessing_job_ids(proxy) == []

        proxy.clean(job_id)
        manager_endpoint_util.setup_job(proxy, job_id, "tool1", "1.0.0")
        transfers = _HeldTransfers()
        transfers.release.set()
        with _held_input_staging(transfers):
            manager_endpoint_util.submit_job(proxy, {"job_id": job_id, **_input_staging_launch_config()})
            _join_staging_threads()
        assert transfers.job_ids == [job_id]
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.active_jobs.active_job_ids() == [job_id]


def test_redelivered_setup_for_a_job_whose_input_staging_failed_is_ignored():
    # A lost ack or a consumer reconnect redelivers the setup message, resubmission count and all.
    with _proxy() as (proxy, manager):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        setup = {"job_id": job_id, "setup": True, **_input_staging_launch_config()}
        with _galaxy_responds(502):
            manager_endpoint_util.submit_job(proxy, setup)
            _join_staging_threads()
        assert proxy.callbacks == [(status.FAILED, job_id)]

        transfers = _HeldTransfers()
        transfers.release.set()
        with _held_input_staging(transfers):
            manager_endpoint_util.submit_job(proxy, {**setup, **_input_staging_launch_config()})
            _join_staging_threads()
        assert transfers.job_ids == []
        assert proxy.active_jobs.active_job_ids() == []
        assert proxy.callbacks == [(status.FAILED, job_id)]


def test_launch_failure_after_staging_inputs_is_not_an_input_staging_failure():
    transfers = _HeldTransfers()
    transfers.release.set()
    with _proxy(_FailingLaunchManager) as (proxy, manager), _held_input_staging(transfers):
        job_id = _launch_jobs(proxy, STAGING_LAUNCH_CONFIG, 1)[0]
        _join_staging_threads()
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.runner_state(job_id) is None
        galaxy_status = manager_endpoint_util.full_status(proxy, status.FAILED, job_id)
        assert galaxy_status["job_stderr"] == "Test failure launching job"


def test_output_staging_failure_tells_galaxy_why():
    with _proxy() as (proxy, manager):
        job_id = _launch_jobs(proxy, OUTPUT_STAGING_LAUNCH_CONFIG, 1)[0]
        job_directory = manager.job_directory(job_id)
        with open(job_directory.calculate_path("dataset_2.dat", "output"), "w") as fh:
            fh.write("output")
        manager.scripted_status = status.COMPLETE
        with _galaxy_responds(502):
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        _assert_galaxy_told(
            proxy, job_id, "output_staging_failed", "Failed to transfer output 'dataset_2.dat': HTTP 502"
        )


def test_retried_output_staging_failure_reports_the_latest_attempt():
    with _launched_job() as (proxy, manager, job_id):
        # Left by an attempt before a restart.
        manager._record_runner_state(job_id, "output_staging_failed", "Failed to transfer output 'dataset_2.dat': HTTP 502")
        manager.scripted_status = status.COMPLETE
        with _postprocessing_failed():
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        _assert_galaxy_told(proxy, job_id, "output_staging_failed", "Failed to transfer output 'dataset_2.dat': OSError")


def test_output_staging_failure_keeps_a_different_earlier_reason():
    # No manager records a reason for a completed job today; one that did would know more.
    with _launched_job() as (proxy, manager, job_id):
        manager._record_runner_state(job_id, "memory_limit_reached", "Out of memory")
        manager.scripted_status = status.COMPLETE
        with _postprocessing_failed():
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        _assert_galaxy_told(proxy, job_id, "memory_limit_reached", "Out of memory")


def test_job_that_failed_to_run_is_not_an_output_staging_failure():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.FAILED
        with _postprocessing_failed():
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.runner_state(job_id) is None


def test_polling_stays_postprocessing_until_failed_outcome_is_persisted():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.COMPLETE
        job_directory = manager.job_directory(job_id)
        storing_failure = threading.Event()
        release = threading.Event()
        real_store_metadata = type(job_directory).store_metadata

        def held_store_metadata(directory, name, *args, **kwds):
            if name == stateful.JOB_FILE_POSTPROCESSING_FAILED:
                storing_failure.set()
                if not release.wait(5):
                    raise AssertionError("Timed out waiting to publish the failed outcome")
            return real_store_metadata(directory, name, *args, **kwds)

        with mock.patch.object(type(job_directory), "store_metadata", held_store_metadata), _postprocessing_failed():
            try:
                proxy.get_status(job_id)
                assert storing_failure.wait(5)
                assert proxy.get_status(job_id) == status.POSTPROCESSING
                assert not job_directory.has_metadata(stateful.JOB_FILE_POSTPROCESSED)
                assert proxy.callbacks == []
            finally:
                release.set()
                _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        assert proxy.get_status(job_id) == status.FAILED
        _wait_for_postprocessing_index_cleared(proxy)


@pytest.mark.parametrize("failed_write", [stateful.JOB_FILE_POSTPROCESSED, stateful.JOB_FILE_POSTPROCESSING_FAILED])
def test_postprocessing_publication_failure_notifies_and_remains_recoverable(failed_write):
    with _temporary_app() as app:
        with _proxy(app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            manager.scripted_status = status.COMPLETE
            job_directory = manager.job_directory(job_id)
            real_write_file = type(job_directory).write_file

            def failing_write_file(directory, name, *args, **kwds):
                if name == failed_write:
                    raise OSError("Test failure publishing postprocessing outcome")
                return real_write_file(directory, name, *args, **kwds)

            # Run the worker inline so its completion and index cleanup are deterministic.
            with mock.patch.object(stateful, "new_thread_for_job", side_effect=lambda manager, phase, job_id, target, **kwds: target()):
                with mock.patch.object(type(job_directory), "write_file", failing_write_file), _postprocessing_failed():
                    assert proxy.get_status(job_id) == status.POSTPROCESSING
            assert proxy.callbacks == [(status.FAILED, job_id)]
            assert _postprocessing_job_ids(proxy) == [job_id]
            assert not job_directory.has_metadata(stateful.JOB_FILE_POSTPROCESSED)

        # Once storage is writable again, a fresh proxy can finish the indexed job.
        with _proxy(app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert proxy.get_status(job_id) == status.COMPLETE
            _wait_for_postprocessing_index_cleared(proxy)


def test_postprocessing_redone_after_a_failed_attempt_reports_its_new_outcome():
    with _temporary_app() as app:
        with _proxy(app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            _interrupt_postprocessing(proxy, manager, job_id)
            # Killed after recording a failed attempt, before marking postprocessing done.
            manager._record_runner_state(job_id, "output_staging_failed", "Failed to transfer job outputs")
            manager.job_directory(job_id).store_metadata(stateful.JOB_FILE_POSTPROCESSING_FAILED, True)

        with _proxy(app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert proxy.get_status(job_id) == status.COMPLETE
            assert proxy.runner_state(job_id) is None
            assert proxy.runner_state_message(job_id) is None


def test_cancelled_status_deactivates_without_notification():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.CANCELLED
        assert proxy.get_status(job_id) == status.CANCELLED
        assert proxy.active_jobs.active_job_ids() == []
        assert manager.deactivated == [job_id]
        # Cancellation is client-initiated and requires no callback.
        time.sleep(.1)
        assert proxy.callbacks == []


def test_terminal_status_is_reported_once():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.FAILED
        proxy.get_status(job_id)
        _wait_for_callback(proxy)
        # Persisted terminal status takes precedence over later manager results.
        manager.scripted_status = status.RUNNING
        for _ in range(3):
            assert proxy.get_status(job_id) == status.FAILED
        assert proxy.callbacks == [(status.FAILED, job_id)]


def test_preprocessing_failure_is_reported_once():
    with _proxy(_FailingLaunchManager) as (proxy, manager):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
        assert proxy.callbacks == [(status.FAILED, job_id)]
        for _ in range(3):
            assert proxy.get_status(job_id) == status.FAILED
        # No postprocessing or second callback is needed before launch.
        time.sleep(.1)
        assert proxy.callbacks == [(status.FAILED, job_id)]


@pytest.mark.parametrize("max_concurrent,expected_peak", [(1, 1), (2, 2), (None, 3)])
def test_staging_concurrency_is_capped_by_preprocess_max_concurrent(max_concurrent, expected_peak):
    transfers = _HeldTransfers()
    with _proxy(preprocess_max_concurrent=max_concurrent) as (proxy, manager), _held_input_staging(transfers):
        job_ids = _launch_jobs(proxy, STAGING_LAUNCH_CONFIG, 3)
        assert sorted(_preprocessing_job_ids(proxy)) == sorted(job_ids)
        transfers.wait_for_started(expected_peak)
        transfers.release.set()
        transfers.wait_for_started(3)
        wait_for(lambda: not _preprocessing_job_ids(proxy), "staging to finish", until=lambda done: done)
    assert transfers.peak == expected_peak


@pytest.mark.parametrize("max_concurrent,expected_peak", [(1, 1), (2, 2), (None, 3)])
def test_staging_concurrency_is_capped_by_postprocess_max_concurrent(max_concurrent, expected_peak):
    transfers = _HeldTransfers()
    with _proxy(postprocess_max_concurrent=max_concurrent) as (proxy, manager):
        job_ids = _launch_jobs(proxy, TEST_LAUNCH_CONFIG, 3)
        manager.scripted_status = status.COMPLETE
        with mock.patch.object(stateful, "postprocess", transfers):
            for job_id in job_ids:
                proxy.get_status(job_id)
            transfers.wait_for_started(expected_peak)
            assert sorted(_postprocessing_job_ids(proxy)) == sorted(job_ids)
            transfers.release.set()
            transfers.wait_for_started(3)
            wait_for(lambda: len(proxy.callbacks) == 3, "terminal callbacks")
    assert transfers.peak == expected_peak
    assert sorted(proxy.callbacks) == sorted((status.COMPLETE, job_id) for job_id in job_ids)


@pytest.mark.parametrize("return_code, expected_sleeps", [(None, 1), ("0", 1), ("104", 0)])
def test_missing_work_dir_output_waits_output_collection_retries(return_code, expected_sleeps):
    """A from_work_dir output the tool never wrote costs only the configured NFS
    revalidations, none when the tool exited non-zero, and the job still completes."""
    with temp_directory() as client_directory, _proxy(output_collection_retries="1") as (proxy, manager):
        galaxy_working_directory = os.path.join(client_directory, "working")
        galaxy_output = os.path.join(client_directory, "dataset_1.dat")
        launch_config = {
            "command_line": "true",
            "remote_staging": {
                "action_mapper": {"default_action": "remote_copy"},
                "client_outputs": {
                    "working_directory": galaxy_working_directory,
                    "output_files": [galaxy_output],
                    "work_dir_outputs": [[os.path.join(galaxy_working_directory, "Log.final.out"), galaxy_output]],
                },
            },
        }
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        proxy.preprocess_and_launch(job_id, launch_config)
        if return_code is not None:
            manager.job_directory(job_id).write_file("return_code", return_code)
        manager.scripted_status = status.COMPLETE
        with mock.patch.object(client_util, "time") as nfs_time:
            proxy.get_status(job_id)
            _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.COMPLETE, job_id)]
        assert nfs_time.sleep.call_args_list == [mock.call(client_util.OUTPUT_COLLECTION_RETRY_SLEEP)] * expected_sleeps
        assert not os.path.exists(galaxy_output)


@pytest.mark.parametrize("option", ["preprocess_max_concurrent", "postprocess_max_concurrent"])
@pytest.mark.parametrize("value", [0, -1, "0"])
def test_staging_cap_below_one_is_rejected_at_startup(option, value):
    with _temporary_app() as app:
        manager = _ScriptedStatusManager("test", app, num_concurrent_jobs=0)
        with pytest.raises(ValueError, match=option):
            StatefulManagerProxy(manager, **{option: value})


@pytest.mark.parametrize("value", [-1, "-1"])
def test_negative_output_collection_retries_is_rejected_at_startup(value):
    with _temporary_app() as app:
        manager = _ScriptedStatusManager("test", app, num_concurrent_jobs=0)
        with pytest.raises(ValueError, match="output_collection_retries"):
            StatefulManagerProxy(manager, output_collection_retries=value)


def test_shutdown_leaves_jobs_queued_for_preprocessing_to_recovery():
    transfers = _HeldTransfers()
    with _temporary_app() as app:
        with _proxy(app=app, preprocess_max_concurrent=1, **FAST_POLLING) as (proxy, manager):
            with _held_input_staging(transfers):
                job_ids = _launch_jobs(proxy, STAGING_LAUNCH_CONFIG, 3)
                transfers.wait_for_started(1)
                waiting = [job_id for job_id in job_ids if job_id != transfers.job_ids[0]]

                proxy.shutdown()
                transfers.release.set()
                _join_staging_threads()

            assert len(transfers.job_ids) == 1
            assert sorted(_preprocessing_job_ids(proxy)) == sorted(waiting)
            for job_id in waiting:
                job_directory = manager.job_directory(job_id)
                assert not job_directory.has_metadata(stateful.JOB_FILE_PREPROCESSED)
                assert not job_directory.has_metadata(stateful.JOB_FILE_PREPROCESSING_FAILED)
            assert proxy.callbacks == []

        recovered = _HeldTransfers()
        recovered.release.set()
        with _proxy(app=app) as (proxy, manager):
            with _held_input_staging(recovered):
                proxy.recover_active_jobs()
                _join_staging_threads()
            assert sorted(recovered.job_ids) == sorted(waiting)
            for job_id in waiting:
                assert manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSED)


def test_shutdown_leaves_jobs_queued_for_postprocessing_to_recovery():
    transfers = _HeldTransfers()
    with _temporary_app() as app:
        with _proxy(app=app, postprocess_max_concurrent=1, **FAST_POLLING) as (proxy, manager):
            job_ids = _launch_jobs(proxy, TEST_LAUNCH_CONFIG, 2)
            manager.scripted_status = status.COMPLETE
            with mock.patch.object(stateful, "postprocess", transfers):
                for job_id in job_ids:
                    proxy.get_status(job_id)
                transfers.wait_for_started(1)
                waiting = next(job_id for job_id in job_ids if job_id != transfers.job_ids[0])

                proxy.shutdown()
                transfers.release.set()
                _join_staging_threads()

            assert len(transfers.job_ids) == 1
            assert _postprocessing_job_ids(proxy) == [waiting]
            job_directory = manager.job_directory(waiting)
            assert not job_directory.has_metadata(stateful.JOB_FILE_POSTPROCESSED)
            assert not job_directory.has_metadata(stateful.JOB_FILE_POSTPROCESSING_FAILED)
            assert (status.FAILED, waiting) not in proxy.callbacks

        with _proxy(app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, waiting)]
            _wait_for_postprocessing_index_cleared(proxy)


def test_job_killed_while_queued_for_a_slot_is_neither_staged_nor_launched():
    transfers = _HeldTransfers()
    with _proxy(preprocess_max_concurrent=1, **FAST_POLLING) as (proxy, manager):
        with _held_input_staging(transfers):
            job_ids = _launch_jobs(proxy, STAGING_LAUNCH_CONFIG, 2)
            transfers.wait_for_started(1)
            staging = transfers.job_ids[0]
            killed = next(job_id for job_id in job_ids if job_id != staging)

            proxy.kill(killed)

            # Leaves the queue while the only slot is still taken.
            wait_for(
                lambda: _preprocessing_job_ids(proxy) == [staging],
                "the killed job to leave the preprocessing index",
            )
            transfers.release.set()
            _join_staging_threads()

        assert transfers.job_ids == [staging]
        assert not manager.job_directory(killed).has_metadata(stateful.JOB_FILE_PREPROCESSED)
        # Clients poll until they are told the job is over.
        assert proxy.get_status(killed) == status.CANCELLED
        assert manager.job_directory(staging).has_metadata(stateful.JOB_FILE_PREPROCESSED)


def test_job_killed_mid_staging_stops_and_does_not_launch():
    transfers = _HeldTransfers()
    two_files = {"name": "input2", "type": "input", "action": {}}
    launch_config = {
        **STAGING_LAUNCH_CONFIG,
        "remote_staging": {"setup": STAGING_LAUNCH_CONFIG["remote_staging"]["setup"] + [two_files]},
    }
    with _proxy() as (proxy, manager), _held_input_staging(transfers):
        job_id = _launch_jobs(proxy, launch_config, 1)[0]
        transfers.wait_for_started(1)

        proxy.kill(job_id)
        transfers.release.set()
        _join_staging_threads()

        assert len(transfers.job_ids) == 1
        assert not manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSED)
        assert proxy.get_status(job_id) == status.CANCELLED


def test_kill_still_reaches_a_process_launched_before_preprocessing_was_marked_done():
    process = subprocess.Popen(["sleep", "60"])
    try:
        with _proxy() as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            manager._record_pid(job_id, process.pid)
            proxy.kill(job_id)
            assert process.wait(5) != 0
    finally:
        process.kill()


def test_killing_a_finished_job_does_not_cancel_its_output_staging():
    with _launched_job() as (proxy, manager, job_id):
        manager._finish_execution(job_id)
        proxy.kill(job_id)
        assert not manager._was_cancelled(job_id)


def test_job_arriving_after_shutdown_does_not_start_staging():
    transfers = _HeldTransfers()
    transfers.release.set()
    with _proxy(preprocess_max_concurrent=1, **FAST_POLLING) as (proxy, manager), _held_input_staging(transfers):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        proxy.shutdown()
        proxy.preprocess_and_launch(job_id, STAGING_LAUNCH_CONFIG)
        _join_staging_threads()
        assert transfers.job_ids == []
        assert _preprocessing_job_ids(proxy) == [job_id]


# One retry each, which would fail a job within milliseconds of Galaxy going down.
OUTAGE_OPTIONS = {
    "staging_circuit_failures": 2,
    "staging_circuit_probe_interval": .01,
    **{
        f"{phase}_action_{option}": value
        for phase in ("preprocess", "postprocess")
        for option, value in (("max_retries", 1), ("interval_start", .001), ("interval_step", 0), ("interval_max", .001))
    },
    **FAST_POLLING,
}


def test_input_staging_waits_out_a_galaxy_outage():
    galaxy = _GalaxyOutage()
    with _proxy(**OUTAGE_OPTIONS) as (proxy, manager), galaxy.serving():
        job_id = _launch_jobs(proxy, _input_staging_launch_config(), 1)[0]
        wait_for(lambda: galaxy.attempts, "staging to keep probing Galaxy", until=lambda attempts: attempts >= 5)
        assert proxy.callbacks == []
        assert _preprocessing_job_ids(proxy) == [job_id]

        galaxy.down = False
        _join_staging_threads()
        assert manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSED)
        assert not manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSING_FAILED)
        assert proxy.callbacks == []


def test_job_killed_while_held_by_a_galaxy_outage_stops_and_leaves_the_others_held():
    galaxy = _GalaxyOutage()
    with _proxy(**OUTAGE_OPTIONS) as (proxy, manager), galaxy.serving():
        killed, held = (proxy.setup_job(job_id, "tool1", "1.0.0") for job_id in ("1", "2"))
        for job_id in (killed, held):
            proxy.preprocess_and_launch(job_id, _input_staging_launch_config())
        wait_for(lambda: galaxy.attempts, "staging to keep probing Galaxy", until=lambda attempts: attempts >= 5)

        proxy.kill(killed)

        wait_for(lambda: _preprocessing_job_ids(proxy) == [held], "the killed job to leave the preprocessing index")
        assert proxy.get_status(killed) == status.CANCELLED
        assert not manager.job_directory(killed).has_metadata(stateful.JOB_FILE_PREPROCESSED)
        # Its skipped transfer did not close the circuit and let the other job out.
        attempts = galaxy.attempts
        wait_for(lambda: galaxy.attempts, "the other job to keep probing", until=lambda now: now > attempts)
        assert _preprocessing_job_ids(proxy) == [held]

        galaxy.down = False
        _join_staging_threads()
        assert manager.job_directory(held).has_metadata(stateful.JOB_FILE_PREPROCESSED)
        assert not manager.job_directory(killed).has_metadata(stateful.JOB_FILE_PREPROCESSED)


def test_output_staging_waits_out_a_galaxy_outage():
    galaxy = _GalaxyOutage()
    with _proxy(**OUTAGE_OPTIONS) as (proxy, manager), galaxy.serving():
        job_id = _launch_jobs(proxy, OUTPUT_STAGING_LAUNCH_CONFIG, 1)[0]
        with open(manager.job_directory(job_id).calculate_path("dataset_2.dat", "output"), "w") as fh:
            fh.write("output")
        manager.scripted_status = status.COMPLETE
        proxy.get_status(job_id)
        wait_for(lambda: galaxy.attempts, "staging to keep probing Galaxy", until=lambda attempts: attempts >= 5)
        assert proxy.callbacks == []

        galaxy.down = False
        _wait_for_callback(proxy)
        assert proxy.callbacks == [(status.COMPLETE, job_id)]
        assert "dataset_2.dat" in galaxy.uploaded


def test_pause_file_holds_staging_until_removed(caplog):
    caplog.set_level(logging.INFO, logger="pulsar.managers.staging.gate")
    transfers = _HeldTransfers()
    transfers.release.set()
    with _temporary_app() as app:
        pause_file = os.path.join(app.persistence_directory, "staging_paused")
        with _proxy(app=app, **FAST_POLLING) as (proxy, manager), _held_input_staging(transfers):
            open(pause_file, "w").close()
            job_id = _launch_jobs(proxy, STAGING_LAUNCH_CONFIG, 1)[0]
            wait_for(
                lambda: [r for r in caplog.records if "staging is paused" in r.getMessage()],
                "the job's staging to be held",
            )
            assert transfers.job_ids == []

            os.remove(pause_file)
            _join_staging_threads()
            assert transfers.job_ids == [job_id]
            assert manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSED)


def test_shutdown_leaves_jobs_held_by_a_galaxy_outage_to_recovery():
    galaxy = _GalaxyOutage()
    with _temporary_app() as app:
        with _proxy(app=app, **OUTAGE_OPTIONS) as (proxy, manager), galaxy.serving():
            job_id = _launch_jobs(proxy, _input_staging_launch_config(), 1)[0]
            wait_for(lambda: galaxy.attempts, "the circuit to open", until=lambda attempts: attempts >= 2)

            proxy.shutdown()
            _join_staging_threads()
            assert _preprocessing_job_ids(proxy) == [job_id]
            assert not manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSING_FAILED)
            assert proxy.callbacks == []

        galaxy.down = False
        with _proxy(app=app) as (proxy, manager), galaxy.serving():
            proxy.recover_active_jobs()
            _join_staging_threads()
            assert manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_PREPROCESSED)


def test_shutdown_interrupts_the_wait_between_retries():
    galaxy = _GalaxyOutage()
    with _proxy(preprocess_action_max_retries=5, preprocess_action_interval_start=600) as (proxy, manager), \
            galaxy.serving():
        job_id = _launch_jobs(proxy, _input_staging_launch_config(), 1)[0]
        wait_for(lambda: galaxy.attempts, "the first attempt")

        proxy.shutdown()
        _join_staging_threads()
        assert _preprocessing_job_ids(proxy) == [job_id]
        assert proxy.callbacks == []


def test_shutdown_leaves_jobs_whose_output_staging_is_held_to_recovery():
    galaxy = _GalaxyOutage()
    with _temporary_app() as app:
        with _proxy(app=app, **OUTAGE_OPTIONS) as (proxy, manager), galaxy.serving():
            job_id = _launch_jobs(proxy, OUTPUT_STAGING_LAUNCH_CONFIG, 1)[0]
            with open(manager.job_directory(job_id).calculate_path("dataset_2.dat", "output"), "w") as fh:
                fh.write("output")
            manager.scripted_status = status.COMPLETE
            proxy.get_status(job_id)
            wait_for(lambda: galaxy.attempts, "the circuit to open", until=lambda attempts: attempts >= 2)

            proxy.shutdown()
            _join_staging_threads()
            assert _postprocessing_job_ids(proxy) == [job_id]
            assert not manager.job_directory(job_id).has_metadata(stateful.JOB_FILE_POSTPROCESSED)
            assert proxy.callbacks == []

        galaxy.down = False
        with _proxy(app=app) as (proxy, manager), galaxy.serving():
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert "dataset_2.dat" in galaxy.uploaded


@pytest.mark.parametrize(
    "failures,max_retries,warned",
    # -1 is no retries, which is enough when the first failure opens the circuit.
    [(3, -1, True), (3, 1, True), (3, 2, False), (3, 0, False), (1, -1, False)],
)
def test_retries_that_end_before_the_circuit_opens_are_warned_about(caplog, failures, max_retries, warned):
    with _proxy(staging_circuit_failures=failures, preprocess_action_max_retries=max_retries,
                postprocess_action_max_retries=0):
        warnings = [r.getMessage() for r in caplog.records if "fails before staging_circuit_failures" in r.getMessage()]
    assert len(warnings) == (1 if warned else 0), warnings
    assert all(w.startswith("preprocess_action_max_retries") for w in warnings)


def test_staging_circuit_failures_below_one_is_rejected_at_startup():
    with _temporary_app() as app:
        manager = _ScriptedStatusManager("test", app, num_concurrent_jobs=0)
        with pytest.raises(ValueError, match="staging_circuit_failures"):
            StatefulManagerProxy(manager, staging_circuit_failures=0)


def test_monitor_can_start_after_external_job_recovery():
    with _proxy(_RecoveringStatusManager) as (proxy, manager):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        manager.job_directory(job_id).store_metadata(
            stateful.JOB_FILE_PREPROCESSED,
            True,
        )
        proxy.active_jobs.activate_job(job_id)
        callback = mock.Mock()
        proxy.set_state_change_callback(callback, start_monitor=False)

        assert not manager.status_checked.wait(.1)
        proxy.recover_active_jobs()
        proxy.start_monitor()

        assert manager.status_checked.wait(1)


def test_recovery_failure_notifies_bound_callback_before_monitor_starts():
    with _proxy(_FailingRecoveryManager) as (proxy, manager):
        proxy.active_jobs.activate_job(TEST_JOB_ID)
        callback = mock.Mock()
        proxy.set_state_change_callback(callback, start_monitor=False)

        proxy.recover_active_jobs()

        callback.assert_called_once_with(status.LOST, TEST_JOB_ID)
        assert proxy.active_jobs.active_job_ids() == []


def test_postprocessing_job_is_tracked_as_active():
    with _launched_job() as (proxy, manager, job_id):
        manager.scripted_status = status.COMPLETE
        with _postprocessing_held() as release:
            assert proxy.get_status(job_id) == status.POSTPROCESSING
            # A restart at this instant must still find the job - postprocessing
            # is the only index it is in.
            assert _postprocessing_job_ids(proxy) == [job_id]
            assert proxy.active_jobs.active_job_ids() == []
            release.set()
        _wait_for_callback(proxy)
        _wait_for_postprocessing_index_cleared(proxy)


def test_recover_active_jobs_redrives_interrupted_postprocessing():
    with _temporary_app() as app:
        with _proxy(app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            _interrupt_postprocessing(proxy, manager, job_id)

        with _proxy(app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert manager.job_directory(job_id).has_metadata(
                stateful.JOB_FILE_POSTPROCESSED
            )
            _wait_for_postprocessing_index_cleared(proxy)


def test_job_killed_between_indexes_is_not_rerun():
    """A job in both indexes is postprocessed, never handed to the runner.

    ``__handle_terminal_status`` indexes the job for postprocessing before it
    removes it from the launched index, so a kill lands in a window where it is
    in both. Recovering it as a launched job would re-run the tool.
    """
    with _temporary_app() as app:
        with _proxy(_RecordingRecoveryManager, app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            _interrupt_postprocessing(proxy, manager, job_id, leave_launched=True)

        with _proxy(_RecordingRecoveryManager, app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert manager.recovered == []
            assert proxy.active_jobs.active_job_ids() == []
            _wait_for_postprocessing_index_cleared(proxy)


def test_terminal_job_left_in_launched_index_is_postprocessed():
    """Killed after the terminal status was recorded, before it was indexed.

    The job is only in the launched index, but its outputs still need staging -
    and the runner's recovery would re-run it.
    """
    with _temporary_app() as app:
        with _proxy(_RecordingRecoveryManager, app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            with manager.job_directory(job_id).lock("status"):
                manager.job_directory(job_id).store_metadata(
                    stateful.JOB_FILE_FINAL_STATUS, status.COMPLETE
                )

        with _proxy(_RecordingRecoveryManager, app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert proxy.callbacks == [(status.COMPLETE, job_id)]
            assert manager.recovered == []
            assert proxy.active_jobs.active_job_ids() == []


def test_interrupted_postprocessing_is_not_reported_lost():
    with _temporary_app() as app:
        with _proxy(app=app) as (proxy, manager):
            job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
            proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
            _interrupt_postprocessing(proxy, manager, job_id)

        with _proxy(app=app) as (proxy, manager):
            proxy.recover_active_jobs()
            _wait_for_callback(proxy)
            assert (status.LOST, job_id) not in proxy.callbacks
            assert proxy.get_status(job_id) == status.COMPLETE


@contextmanager
def _temporary_app():
    """An app that can outlive one proxy, for tests that restart Pulsar over its state."""
    app = minimal_app_for_managers()
    try:
        yield app
    finally:
        rmtree(app.staging_directory, ignore_errors=True)


@contextmanager
def _proxy(manager_class=_ScriptedStatusManager, app=None, **proxy_options):
    """Yield a proxy, owning the app whose staging directory it uses.

    Pass ``app`` to build a second proxy over state a first one left behind -
    what a restarted Pulsar sees. The caller then owns the cleanup.
    """
    owns_app = app is None
    if owns_app:
        app = minimal_app_for_managers()
    manager = manager_class("test", app, num_concurrent_jobs=0)
    proxy = _RecordingStatefulManagerProxy(manager, **proxy_options)
    try:
        yield proxy, manager
    finally:
        try:
            proxy.shutdown()
        except Exception:
            pass
        if owns_app:
            rmtree(app.staging_directory, ignore_errors=True)


@contextmanager
def _launched_job():
    with _proxy() as (proxy, manager):
        job_id = proxy.setup_job(TEST_JOB_ID, "tool1", "1.0.0")
        proxy.preprocess_and_launch(job_id, TEST_LAUNCH_CONFIG)
        assert proxy.active_jobs.active_job_ids() == [job_id]
        yield proxy, manager, job_id


@contextmanager
def _postprocessing_held(timeout=5):
    """Hold postprocessing until the test releases it.

    ``get_status`` starts postprocessing on its own thread and then reports
    POSTPROCESSING only while that thread has not finished.  These jobs have
    nothing to stage, so the thread can finish first and ``get_status`` returns
    the terminal status instead - correct behaviour, but it makes any assertion
    on POSTPROCESSING a race.
    """
    release = threading.Event()
    real_postprocess = stateful.postprocess

    def held_postprocess(*args, **kwds):
        if not release.wait(timeout):
            raise AssertionError("Timed out waiting for postprocessing to be released.")
        return real_postprocess(*args, **kwds)

    with mock.patch.object(stateful, "postprocess", held_postprocess):
        yield release


@contextmanager
def _postprocessing_failed():
    """Postprocessing that runs as usual but could not stage the job's outputs."""
    real_postprocess = stateful.postprocess

    def failed_postprocess(*args, **kwds):
        real_postprocess(*args, **kwds)
        # What the real ``postprocess`` raises when an output could not be staged out.
        raise output_staging_failure([("dataset_2.dat", OSError())])

    with mock.patch.object(stateful, "postprocess", failed_postprocess):
        yield


@contextmanager
def _galaxy_responds(status_code):
    """Fail every transfer to or from Galaxy as the requests transport does, URL and all."""
    def fail(url, path):
        response = requests.Response()
        response.status_code = status_code
        response.url = url
        raise requests.HTTPError(f"{status_code} Server Error: Bad Gateway for url: {url}", response=response)

    with mock.patch.object(action_mapper, "get_file", fail), mock.patch.object(action_mapper, "post_file", fail):
        yield


class _GalaxyOutage:
    """Galaxy's job files API, unreachable until the test brings it back."""

    def __init__(self):
        self.down = True
        self.attempts = 0
        self.uploaded = []

    @contextmanager
    def serving(self):
        with mock.patch.object(action_mapper, "get_file", self._get_file), \
                mock.patch.object(action_mapper, "post_file", self._post_file):
            yield

    def _reachable(self, url):
        self.attempts += 1
        if self.down:
            raise requests.ConnectionError(f"Failed to connect to {url}")

    def _get_file(self, url, path):
        self._reachable(url)
        with open(path, "w") as fh:
            fh.write("input")

    def _post_file(self, url, path):
        self._reachable(url)
        self.uploaded.append(os.path.basename(path))


def _assert_galaxy_told(proxy, job_id, runner_state, runner_state_message):
    galaxy_status = manager_endpoint_util.full_status(proxy, status.FAILED, job_id)
    assert galaxy_status["runner_state"] == runner_state
    assert galaxy_status["runner_state_message"] == runner_state_message
    # Nowhere Galaxy shows the user.
    for shown in ("runner_state_message", "stdout", "stderr", "job_stdout", "job_stderr"):
        assert JOB_KEY not in (galaxy_status[shown] or ""), shown
    return galaxy_status


class _HeldTransfers:
    """Holds each transfer until released, recording which jobs got that far.

    Pass it as ``postprocess`` to replace that step whole, or use ``_held_input_staging``
    to run the real ``preprocess`` with this as the file action.
    """

    def __init__(self):
        self.release = threading.Event()
        self.job_ids = []
        self.peak = 0
        self._running = 0
        self._lock = threading.Lock()

    def __call__(self, job_directory, *args, **kwds):
        self._hold(os.path.basename(job_directory.path))
        return True

    def write_to_path(self, path):
        # <staging directory>/<job id>/inputs/<name>
        self._hold(path.split(os.sep)[-3])

    def _hold(self, job_id):
        with self._lock:
            self.job_ids.append(job_id)
            self._running += 1
            self.peak = max(self.peak, self._running)
        self.release.wait(5)
        with self._lock:
            self._running -= 1

    def wait_for_started(self, count):
        """Wait for exactly ``count`` transfers, then check no more start."""
        wait_for(lambda: len(self.job_ids) == count, f"{count} transfers to start")
        time.sleep(.2)
        assert len(self.job_ids) == count


def _launch_jobs(proxy, launch_config, count):
    job_ids = [proxy.setup_job(str(i), "tool1", "1.0.0") for i in range(1, count + 1)]
    for job_id in job_ids:
        proxy.preprocess_and_launch(job_id, launch_config)
    return job_ids


def _held_input_staging(transfers):
    return mock.patch.object(staging_pre, "from_dict", return_value=transfers)


def _join_staging_threads(timeout=5):
    for thread in threading.enumerate():
        if "[action=preprocess]" in thread.name or "[action=postprocess]" in thread.name:
            thread.join(timeout)
            assert not thread.is_alive(), f"{thread.name} did not finish"


def _wait_for_callback(proxy, timeout=5):
    wait_for(lambda: proxy.callbacks, "a state change callback", timeout=timeout)


def _wait_for_postprocessing_index_cleared(proxy, timeout=5):
    wait_for(
        lambda: _postprocessing_job_ids(proxy),
        "the postprocessing index to be cleared",
        until=lambda job_ids: job_ids == [],
        timeout=timeout,
    )


def _preprocessing_job_ids(proxy):
    return proxy.active_jobs.active_job_ids(active_status=stateful.ACTIVE_STATUS_PREPROCESSING)


def _postprocessing_job_ids(proxy):
    return proxy.active_jobs.active_job_ids(
        active_status=stateful.ACTIVE_STATUS_POSTPROCESSING
    )


def _interrupt_postprocessing(proxy, manager, job_id, leave_launched=False):
    """Leave behind what a Pulsar killed mid-postprocessing leaves behind.

    A terminal status on disk, an entry in the postprocessing index, and no
    outputs staged. ``leave_launched`` models the narrower kill window between
    the two index writes, where the job is in both.
    """
    job_directory = manager.job_directory(job_id)
    with job_directory.lock("status"):
        job_directory.store_metadata(stateful.JOB_FILE_FINAL_STATUS, status.COMPLETE)
    proxy.active_jobs.activate_job(
        job_id, active_status=stateful.ACTIVE_STATUS_POSTPROCESSING
    )
    if not leave_launched:
        proxy.active_jobs.deactivate_job(job_id)
    assert not job_directory.has_metadata(stateful.JOB_FILE_POSTPROCESSED)
