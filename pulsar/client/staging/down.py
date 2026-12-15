"""Code run on the client side for unstaging complete Pulsar jobs."""
import fnmatch
import glob
from contextlib import contextmanager
from json import loads
from logging import getLogger
from os.path import (
    join,
    relpath,
)

from ..action_mapper import FileActionMapper
from ..staging import COMMAND_VERSION_FILENAME
from ..transport.redact import without_query
from ..transport.transient import (
    http_status_code,
    is_transport_error,
)

log = getLogger(__name__)


def _is_glob(name):
    return glob.escape(name) != name


def finish_job(client, cleanup_job, job_completed_normally, client_outputs, pulsar_outputs):
    """Process for "un-staging" a complete Pulsar job.

    This function is responsible for downloading results from remote
    server and cleaning up Pulsar staging directory (if needed.)
    """
    collection_failure_exceptions = []
    if job_completed_normally:
        output_collector = ClientOutputCollector(client)
        action_mapper = FileActionMapper(client)
        results_stager = ResultsCollector(output_collector, action_mapper, client_outputs, pulsar_outputs)
        collection_failure_exceptions = results_stager.collect()
    _clean(collection_failure_exceptions, cleanup_job, client)
    return collection_failure_exceptions


class ClientOutputCollector:

    def __init__(self, client):
        self.client = client

    def collect_output(self, results_collector, output_type, action, name):
        # This output should have been handled by the Pulsar.
        if not action.staging_action_local:
            return False

        working_directory = results_collector.client_outputs.working_directory
        self.client.fetch_output(
            path=action.path,
            name=name,
            working_directory=working_directory,
            output_type=output_type,
            action_type=action.action_type
        )
        return True


class ResultsCollector:

    def __init__(self, output_collector, action_mapper, client_outputs, pulsar_outputs):
        self.output_collector = output_collector
        self.action_mapper = action_mapper
        self.client_outputs = client_outputs
        self.pulsar_outputs = pulsar_outputs
        self.downloaded_working_directory_files = []
        # Pulsar names of outputs whose collection found no source file.
        self.missing_sources = set()
        self.exception_tracker = DownloadExceptionTracker()
        self.output_files = client_outputs.output_files
        self.working_directory_contents = pulsar_outputs.working_directory_contents or []
        self.metadata_directory_contents = pulsar_outputs.metadata_directory_contents or []
        self.job_directory_contents = pulsar_outputs.job_directory_contents or []

    def collect(self):
        self.__collect_working_directory_outputs()
        self.__collect_outputs()
        self.__collect_version_file()
        self.__collect_other_working_directory_files()
        self.__collect_metadata_directory_files()
        self.__collect_job_directory_files()
        return self.exception_tracker.collection_failure_exceptions

    def __collect_working_directory_outputs(self):
        working_directory = self.client_outputs.working_directory
        # Fetch explicit working directory outputs.
        for source_file, output_file in self.client_outputs.work_dir_outputs:
            name = relpath(source_file, working_directory)

            # Check if this represents a directory by looking for files under this path in remote contents
            directory_pattern = name + "/"
            directory_files = [f for f in self.working_directory_contents if f.startswith(directory_pattern)]

            if directory_files:
                # Download all files in the directory
                for remote_file_name in directory_files:
                    # Calculate local output path relative to the output_file directory
                    relative_path_in_dir = relpath(remote_file_name, name)
                    local_output_path = join(output_file, relative_path_in_dir)
                    pulsar = self.pulsar_outputs.path_helper.remote_name(remote_file_name)
                    if self._attempt_collect_output('output_workdir', path=local_output_path, name=pulsar):
                        self.downloaded_working_directory_files.append((pulsar, local_output_path))
            else:
                if (
                    self.pulsar_outputs.working_directory_contents is not None
                    and name not in self.working_directory_contents
                    and _is_glob(name)
                ):
                    # Like Galaxy's job script, collect a glob only if it matches
                    # exactly one file. Otherwise leave the output in output_files,
                    # so the file the tool wrote to its regular path is collected
                    # instead. An exact name missing from the listing is still
                    # attempted: NFS may not have shown it yet, and collection
                    # re-checks a missing source before giving up.
                    matching = fnmatch.filter(self.working_directory_contents, name)
                    if len(matching) != 1:
                        continue
                    name = matching[0]
                pulsar = self.pulsar_outputs.path_helper.remote_name(name)
                if self._attempt_collect_output('output_workdir', path=output_file, name=pulsar):
                    self.downloaded_working_directory_files.append((pulsar, output_file))
                if pulsar in self.missing_sources:
                    # Like Galaxy's job script, keep the tool's regular output instead.
                    continue
                # Remove from full output_files list so don't try to download directly.
                try:
                    self.output_files.remove(output_file)
                except ValueError:
                    raise Exception(f"Failed to remove {output_file} from {self.output_files}")

    def __collect_outputs(self):
        # Legacy Pulsar not returning list of files, iterate over the list of
        # expected outputs for tool.
        for output_file in self.output_files:
            # Fetch output directly...
            output_generated = self.pulsar_outputs.has_output_file(output_file)
            if output_generated:
                self._attempt_collect_output('output', output_file)

            for galaxy_path, pulsar in self.pulsar_outputs.output_extras(output_file).items():
                self._attempt_collect_output('output', path=galaxy_path, name=pulsar)
            # else not output generated, do not attempt download.

    def __collect_version_file(self):
        version_file = self.client_outputs.version_file
        pulsar_output_directory_contents = self.pulsar_outputs.output_directory_contents
        if version_file and COMMAND_VERSION_FILENAME in pulsar_output_directory_contents:
            self._attempt_collect_output('output', version_file, name=COMMAND_VERSION_FILENAME)

    def __collect_other_working_directory_files(self):
        self.__collect_directory_files(
            self.client_outputs.working_directory,
            self.working_directory_contents,
            'output_workdir',
        )

    def __collect_metadata_directory_files(self):
        self.__collect_directory_files(
            self.client_outputs.metadata_directory,
            self.metadata_directory_contents,
            'output_metadata',
        )

    def __collect_job_directory_files(self):
        self.__collect_directory_files(
            self.client_outputs.job_directory,
            self.job_directory_contents,
            'output_jobdir',
        )

    def __realized_dynamic_file_source_references(self):
        references = {"filename": [], "extra_files": []}

        def record_references(from_dict):
            if isinstance(from_dict, list):
                for v in from_dict:
                    record_references(v)
            elif isinstance(from_dict, dict):
                for k, v in from_dict.items():
                    if k in references:
                        references[k].append(v)
                    if isinstance(v, (list, dict)):
                        record_references(v)

        def parse_and_record_references(json_content):
            try:
                as_dict = loads(json_content)
                record_references(as_dict)
            except Exception as e:
                log.warning("problem parsing galaxy.json %s" % e)

        realized_dynamic_file_sources = (self.pulsar_outputs.realized_dynamic_file_sources or [])
        for realized_dynamic_file_source in realized_dynamic_file_sources:
            contents = realized_dynamic_file_source["contents"]
            source_type = realized_dynamic_file_source["type"]
            assert source_type in ["galaxy", "legacy_galaxy"], source_type
            if source_type == "galaxy":
                parse_and_record_references(contents)
            else:
                for line in contents.splitlines():
                    parse_and_record_references(line)

        return references

    def __collect_directory_files(self, directory, contents, output_type):
        if directory is None:  # e.g. output_metadata_directory
            return

        dynamic_file_source_references = self.__realized_dynamic_file_source_references()

        # Fetch remaining working directory outputs of interest.
        for name in contents:
            collect = False
            if (
                self.client_outputs.dynamic_match(name)
                or name in dynamic_file_source_references["filename"]
                or any(name.startswith(r) for r in dynamic_file_source_references["extra_files"])
            ):
                collect = True

            if collect:
                output_file = join(directory, self.pulsar_outputs.path_helper.local_name(name))
                if (name, output_file) in self.downloaded_working_directory_files:
                    continue
                log.debug(f"collecting dynamic {output_type} file {name}")
                if self._attempt_collect_output(output_type=output_type, path=output_file, name=name):
                    self.downloaded_working_directory_files.append((name, output_file))

    def _attempt_collect_output(self, output_type, path, name=None):
        # path is final path on galaxy server (client)
        # name is the 'name' of the file on the Pulsar server (possible a relative)
        # path.
        collected = False
        with self.exception_tracker():
            action = self.action_mapper.action({"path": path}, output_type)
            if self._collect_output(output_type, action, name):
                collected = True

        return collected

    def _collect_output(self, output_type, action, name):
        log.info(f"collecting output {name} with action {action}")
        try:
            return self.output_collector.collect_output(self, output_type, action, name)
        except (ImportError, MemoryError, SystemError):
            # Genuine infrastructure failures must never be downgraded.
            raise
        except Exception as e:
            if http_status_code(e) == 403:
                # The Galaxy server authoritatively refused this upload (HTTP
                # 403). The usual cause is the output's dataset being purged or
                # deleted while the job ran — Galaxy is the source of truth for
                # the dataset's state, retrying cannot help, and the tool itself
                # ran, so this must not fail the job. Surface the path/output so
                # the reason is visible rather than a generic failure.
                #
                # Checked before the OSError branch below because
                # requests.HTTPError is itself an OSError subclass.
                log.warning(
                    "Galaxy refused output '%s' (HTTP 403) at %s; not failing the job. "
                    "This is expected when the output dataset was purged or deleted "
                    "while the job was running.",
                    name,
                    _url_or_path(action),
                )
                return False
            if _allow_collect_failure(output_type, e):
                if isinstance(e, FileNotFoundError):
                    self.missing_sources.add(name)
                log.warning(
                    "Allowed failure collecting output '%s' to %s, will not force job failure but generally"
                    " indicates a tool failure: %s",
                    name,
                    getattr(action, "path", action),
                    e,
                )
            else:
                raise


def _url_or_path(action):
    """Where ``action`` stages its file, as the log shows it: its URL's query holds the job key."""
    url = getattr(action, "url", None)
    return without_query(url) if url else getattr(action, "path", action)


class DownloadExceptionTracker:

    def __init__(self):
        self.collection_failure_exceptions = []

    @contextmanager
    def __call__(self):
        try:
            yield
        except Exception as e:
            self.collection_failure_exceptions.append(e)


def _clean(collection_failure_exceptions, cleanup_job, client):
    failed = (len(collection_failure_exceptions) > 0)
    do_clean = (not failed and cleanup_job != "never") or cleanup_job == "always"
    if do_clean:
        message = "Cleaning up job (job_id [%s], failed [%s], cleanup_job [%s])"
    else:
        message = "Skipping job cleanup (job_id [%s], failed [%s], cleanup_job [%s])"
    log.debug(message % (client.job_id, failed, cleanup_job))
    if do_clean:
        try:
            client.clean()
        except Exception:
            log.warning("Failed to cleanup remote Pulsar job")


def _allow_collect_failure(output_type, exception):
    """Whether a collection failure may be downgraded to a warning instead of failing the job.

    Only working-directory outputs are eligible: a failure collecting one
    generally indicates a tool problem rather than an infrastructure one, so it
    should not force the job to fail.

    Infrastructure failures are never downgraded, even for working-directory
    outputs — they must fail the job, or a job that never staged its data out
    reports as green in Galaxy with zero-length outputs. Two shapes count:
    ``OSError`` (disk full, local I/O, and the requests transport, whose
    ``HTTPError`` is an ``OSError``) and ``PulsarClientTransportError`` (the
    curl and urllib transports, which subclass plain ``Exception``).

    A missing output file (``FileNotFoundError``) is excluded from that rule: it
    is an expected, recoverable condition — e.g. a ``from_work_dir`` output a
    tool legitimately did not produce, which Galaxy represents as an empty
    dataset — so it remains an allowed failure.
    """
    if output_type not in ['output_workdir']:
        return False
    if isinstance(exception, OSError) and not isinstance(exception, FileNotFoundError):
        return False
    return not is_transport_error(exception)


__all__ = ('finish_job',)
