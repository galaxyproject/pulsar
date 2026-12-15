"""Upload a job's outputs to the targets Galaxy issues for them.

With remote metadata, the job's metadata step writes the outputs Galaxy will import
into the job's object store staging directory, with a manifest: one JSON record per
file, naming it by a path relative to that directory. After the job, Pulsar sends
Galaxy the records (each file's size in place of its path) and uploads each file to
the target Galaxy answers with: a single PUT, or a multipart upload whose parts Pulsar
PUTs, up to the target's ``max_concurrency`` at once (one at a time if it names none),
and Galaxy then completes. Completing reports the ETag each part's PUT answered
with, or null where it answered without one (Azure's Put Block does): what to check
is Galaxy's call. Targets may point straight at Galaxy's object store,
so no storage credentials reach the job. A target URL relative to the targets URL is
resolved against it, as for an HTTP redirect.
"""
import json
import logging
import os
import stat
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from functools import partial
from itertools import islice
from typing import (
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    TYPE_CHECKING,
)
from urllib.parse import urljoin

import requests

from pulsar.client.transport import put_file
from pulsar.client.transport.redact import requests_errors_without_queries
from pulsar.client.transport.requests import raise_unless_success

if TYPE_CHECKING:
    from pulsar.managers.staging.metrics import TransferMetrics
    from pulsar.managers.util.retry import RetryActionExecutor

log = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.jsonl"
# Seconds to wait to connect to Galaxy, and for its answer, when asking for targets
# and completing multipart uploads: a stalled request must fail and be retried rather
# than hold the postprocessing slot forever.
GALAXY_REQUEST_TIMEOUT = (30, 300)

# A staged file: its path, size and the manifest record describing it to Galaxy.
StagedFile = Tuple[str, int, Dict[str, Any]]
# Runs a request, given its URL, the request and a description. See ``_execute``.
Execute = Callable[[str, Callable[[], Any], str], Any]


class OutputStagingError(Exception):
    """The staged outputs, or the targets Galaxy issued for them, cannot be uploaded as described."""


class _JobCancelled(Exception):
    """The job was cancelled, so the rest of its uploads are skipped."""


class _Request(NamedTuple):
    """Names a request's host to the executor's gate, as a staging action's ``url`` does."""

    url: str


def upload_outputs(
    staging_directory: str,
    targets_url: str,
    action_executor: "RetryActionExecutor",
    was_cancelled: Callable[[], Optional[bool]],
    metrics: Optional["TransferMetrics"] = None,
) -> None:
    """Upload the files the manifest in ``staging_directory`` lists to the targets Galaxy issues.

    Counts each file in ``metrics`` once its upload is complete.
    """
    if os.path.islink(staging_directory):
        raise OutputStagingError("The object store staging directory is a symlink.")
    manifest_path = os.path.join(staging_directory, MANIFEST_NAME)
    try:
        manifest_mode = os.lstat(manifest_path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(manifest_mode):
        # A symlink could make Pulsar read and forward any file it can; a FIFO would block it.
        raise OutputStagingError("The output manifest is not a regular file.")
    staged = _read_manifest(staging_directory, manifest_path)
    if not staged or was_cancelled():
        return
    execute = partial(_execute, action_executor, was_cancelled)
    try:
        _upload_staged(staged, targets_url, execute, metrics)
    except _JobCancelled:
        log.info("Skipped uploading outputs, job is cancelled")


def _execute(
    action_executor: "RetryActionExecutor",
    was_cancelled: Callable[[], Optional[bool]],
    url: str,
    request: Callable[[], Any],
    description: str,
) -> Any:
    """Run ``request``, retrying it, and holding it while staging to the host of ``url`` is held.

    That host is Galaxy or, for an upload to a presigned URL, the object store: each is held
    for its own outages only. Raises ``_JobCancelled`` once the job is cancelled, also if it
    was held at the time.
    """
    result = action_executor.execute(request, description, hold=action_executor.hold(_Request(url), was_cancelled))
    if was_cancelled():
        # The executor may have skipped the request, leaving no result to go on with.
        raise _JobCancelled()
    return result


def _upload_staged(
    staged: List[StagedFile], targets_url: str, execute: Execute, metrics: Optional["TransferMetrics"]
) -> None:
    files = [{**record, "size": size} for _, size, record in staged]
    targets = execute(targets_url, partial(_request_targets, targets_url, files), "requesting output targets")
    if not isinstance(targets, list) or len(targets) != len(staged):
        raise OutputStagingError("Galaxy did not issue one target per staged output.")
    for (_, size, _), target in zip(staged, targets):
        _validate_target(target, size)
    for (path, size, _), target in zip(staged, targets):
        _upload(path, size, target, targets_url, execute)
        if metrics is not None:
            metrics.record_file(path)


def _read_manifest(staging_directory: str, manifest_path: str) -> List[StagedFile]:
    staged = []
    # O_NOFOLLOW: the job may have swapped in a symlink since the check above.
    with os.fdopen(os.open(manifest_path, os.O_RDONLY | os.O_NOFOLLOW)) as manifest:
        for number, line in enumerate(manifest, start=1):
            try:
                record = json.loads(line)
            except ValueError as e:
                raise OutputStagingError(f"Line {number} of the output manifest is not JSON.") from e
            if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                raise OutputStagingError(f"Line {number} of the output manifest names no path.")
            path = _staged_file(staging_directory, record.pop("path"))
            staged.append((path, os.lstat(path).st_size, record))
    return staged


def _staged_file(staging_directory: str, relative_path: str) -> str:
    """The regular file ``relative_path`` names inside the staging directory, reached without symlinks.

    Pulsar uploads with its own privileges, so the manifest must not name any other file. The
    upload reopens the file by name, once per part and retry, so a process of the job's user
    still running after the job could swap a symlink in after this check.
    """
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise OutputStagingError(f"Output manifest names a path outside the staging directory: {relative_path!r}")
    path = staging_directory
    mode = 0
    for part in parts:
        path = os.path.join(path, part)
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            raise OutputStagingError(f"Output manifest names a missing file: {relative_path!r}")
        if stat.S_ISLNK(mode):
            raise OutputStagingError(f"Output manifest names a path through a symlink: {relative_path!r}")
    if not stat.S_ISREG(mode):
        raise OutputStagingError(f"Output manifest names something other than a file: {relative_path!r}")
    return path


def _request_targets(targets_url: str, files: List[Dict[str, Any]]) -> Any:
    with requests_errors_without_queries(targets_url), requests.post(
        targets_url, json={"files": files}, timeout=GALAXY_REQUEST_TIMEOUT, allow_redirects=False
    ) as response:
        raise_unless_success(response)
        return response.json().get("targets")


def _validate_target(target: Any, size: int) -> None:
    """Check that ``target`` has every field ``_upload`` reads, so a bad one fails before any upload."""
    target_type = target.get("type") if isinstance(target, dict) else None
    if target_type == "put":
        _require_string(target, "url")
        _require_headers(target)
        return
    if target_type != "multipart":
        raise OutputStagingError(f"Galaxy issued an unknown output target type: {target_type!r}")
    max_concurrency = target.get("max_concurrency", 1)
    if not _is_int(max_concurrency) or max_concurrency < 1:
        raise OutputStagingError(f"Galaxy issued an invalid max_concurrency for a multipart target: {max_concurrency!r}")
    _require_string(target, "complete_url")
    parts = target.get("parts")
    # An empty output has no parts; the coverage check below refuses an empty list for any other.
    if not isinstance(parts, list) or not all(isinstance(part, dict) for part in parts):
        raise OutputStagingError("A multipart output target has no list of parts.")
    for part in parts:
        _require_string(part, "url")
        _require_headers(part)
        if not all(_is_int(part.get(field)) for field in ("part_number", "offset", "size")):
            raise OutputStagingError("A part of a multipart output target lacks an integer part_number, offset or size.")
    if len({part["part_number"] for part in parts}) != len(parts):
        raise OutputStagingError("The parts of a multipart output target repeat a part number.")
    covered = 0
    for part in sorted(parts, key=lambda part: part["offset"]):
        if part["offset"] != covered or part["size"] <= 0:
            raise OutputStagingError("The parts of a multipart output target overlap or leave gaps.")
        covered += part["size"]
    if covered != size:
        raise OutputStagingError("The parts of a multipart output target do not cover the output.")


def _require_string(target: Dict[str, Any], field: str) -> None:
    if not isinstance(target.get(field), str):
        raise OutputStagingError(f"An output target has no {field}.")


def _require_headers(target: Dict[str, Any]) -> None:
    headers = target.get("headers")
    if headers is None:
        return
    if not isinstance(headers, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in headers.items()
    ):
        raise OutputStagingError("An output target's headers are not a mapping of strings.")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _upload(path: str, size: int, target: Dict[str, Any], targets_url: str, execute: Execute) -> None:
    if target["type"] == "put":
        url = urljoin(targets_url, target["url"])
        upload = partial(put_file, url, path, size=size, headers=target.get("headers"))
        execute(url, upload, f"uploading {path}")
        return
    parts = target["parts"]
    etags = _upload_parts(path, parts, targets_url, execute, target.get("max_concurrency", 1))
    completed = [{"part_number": part["part_number"], "etag": etags[part["part_number"]]} for part in parts]
    complete_url = urljoin(targets_url, target["complete_url"])
    execute(complete_url, partial(_complete, complete_url, completed), f"completing the upload of {path}")


def _upload_parts(
    path: str,
    parts: List[Dict[str, Any]],
    targets_url: str,
    execute: Execute,
    max_concurrency: int,
) -> Dict[int, Optional[str]]:
    """PUT the parts, up to ``max_concurrency`` at once, and return each part's ETag by part number.

    A part starts only as another succeeds, and none once one has failed; that part's error is
    raised after the parts still in flight finish.
    """
    etags: Dict[int, Optional[str]] = {}
    not_started = iter(parts)
    running: Dict[Future[Optional[str]], Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(max_concurrency, len(parts)))) as pool:

        def start(count: int) -> None:
            for part in islice(not_started, count):
                running[pool.submit(_upload_part, path, part, targets_url, execute)] = part

        start(max_concurrency)
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                etags[running.pop(future)["part_number"]] = future.result()
            start(len(done))
    return etags


def _upload_part(path: str, part: Dict[str, Any], targets_url: str, execute: Execute) -> Optional[str]:
    url = urljoin(targets_url, part["url"])
    upload_part = partial(put_file, url, path, offset=part["offset"], size=part["size"], headers=part.get("headers"))
    response_headers = execute(url, upload_part, f"uploading part {part['part_number']} of {path}")
    return response_headers.get("etag")


def _complete(complete_url: str, parts: List[Dict[str, Any]]) -> None:
    with requests_errors_without_queries(complete_url), requests.post(
        complete_url, json={"parts": parts}, timeout=GALAXY_REQUEST_TIMEOUT, allow_redirects=False
    ) as response:
        raise_unless_success(response)
