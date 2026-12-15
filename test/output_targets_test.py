"""Uploading a job's outputs to targets Galaxy issues (remote object store staging).

A fake Galaxy issues the targets and stands in for the object store they point at:
single PUTs, or multipart uploads completed through Galaxy.
"""
import json
import os
import socket
import threading
import traceback
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Set,
)
from urllib.parse import parse_qs

import pytest
import requests
from webtest import TestApp

from pulsar.client.transport.transient import http_status_code
from pulsar.managers.base import JobDirectory
from pulsar.managers.staging import output_targets
from pulsar.managers.staging.failure import StagingFailure
from pulsar.managers.staging.gate import (
    staging_target,
    StagingGate,
)
from pulsar.managers.staging.metrics import (
    POSTPROCESS,
    transfer_metrics_file_name,
)
from pulsar.managers.staging.output_targets import (
    MANIFEST_NAME,
    OutputStagingError,
    upload_outputs,
)
from pulsar.managers.staging.post import postprocess
from pulsar.managers.util.retry import RetryActionExecutor
from .test_utils import (
    put_file_implementations,
    server_for_test_app,
    silent_server,
    temp_directory,
    wait_for,
)


class FakeGalaxy:
    """Issues output targets and receives the uploads made to them."""

    def __init__(
        self,
        part_size: Optional[int] = None,
        failing_puts: int = 0,
        put_status: str = "502 Bad Gateway",
        prefix: str = "",
        relative_urls: bool = False,
        part_etags: bool = True,
        max_concurrency: Optional[int] = None,
        failing_parts: Optional[Set[int]] = None,
        on_part: Optional[Callable[[int], None]] = None,
    ):
        self.part_size = part_size
        # The store's upload_max_concurrency, which Galaxy issues with a multipart target.
        self.max_concurrency = max_concurrency
        # Parts whose every PUT fails.
        self.failing_parts = failing_parts or set()
        # Called with a part's number while its PUT is in flight, before the fake answers it.
        self.on_part = on_part
        self.part_puts: List[int] = []
        self.finished_parts: List[int] = []
        self.max_in_flight = 0
        self.changed = threading.Condition()
        self._in_flight = 0
        # Azure's Put Block answers without an ETag.
        self.part_etags = part_etags
        # Galaxy may answer with URLs relative to the targets URL for uploads it handles itself.
        self.prefix = prefix
        self.relative_urls = relative_urls
        self.failing_puts = failing_puts
        self.put_status = put_status
        self.targets_requests: List[Dict[str, Any]] = []
        self.objects: Dict[str, bytes] = {}
        self.parts: Dict[str, Dict[int, bytes]] = {}
        self.completions: Dict[str, List[Dict[str, Any]]] = {}
        self.put_environs: List[Dict[str, Any]] = []
        self.targets_override: Optional[List[Dict[str, Any]]] = None

    def __call__(self, environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ["PATH_INFO"]
        length = environ.get("CONTENT_LENGTH")
        body = environ["wsgi.input"].read(int(length)) if length else b""
        base = "" if self.relative_urls else f"http://{environ['HTTP_HOST']}{self.prefix}/"
        if not path.startswith(self.prefix):
            return _respond(start_response, "404 Not Found", b"")
        path = path[len(self.prefix):]
        if path == "/redirect":
            return _respond(start_response, "302 Found", b"", headers=[("Location", "/targets")])
        if method == "POST" and path == "/targets":
            request = json.loads(body)
            self.targets_requests.append(request)
            targets = self.targets_override
            if targets is None:
                targets = [self._target(base, str(i), f["size"]) for i, f in enumerate(request["files"])]
            return _respond(start_response, "200 OK", json.dumps({"targets": targets}).encode(), "application/json")
        if method == "PUT" and path.startswith("/objects/"):
            self.put_environs.append({k: v for k, v in environ.items() if k.startswith(("HTTP_", "CONTENT_"))})
            if self.failing_puts:
                self.failing_puts -= 1
                return _respond(start_response, self.put_status, b"no")
            key = path[len("/objects/"):]
            part = parse_qs(environ.get("QUERY_STRING", "")).get("part")
            if part:
                part_number = int(part[0])
                if not self._put_part(key, part_number, body):
                    return _respond(start_response, self.put_status, b"no")
                etag = f'"etag-{key}-{part_number}"' if self.part_etags else None
            else:
                self.objects[key] = body
                etag = f'"etag-{key}"'
            return _respond(start_response, "200 OK", b"", headers=[("ETag", etag)] if etag else [])
        if method == "POST" and path.startswith("/complete/"):
            key = path[len("/complete/"):]
            self.completions[key] = json.loads(body)["parts"]
            parts = self.parts.get(key, {})
            self.objects[key] = b"".join(parts[n] for n in sorted(parts))
            return _respond(start_response, "200 OK", b"{}", "application/json")
        return _respond(start_response, "404 Not Found", b"")

    def _put_part(self, key: str, part_number: int, body: bytes) -> bool:
        with self.changed:
            self.part_puts.append(part_number)
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            if self.on_part:
                self.on_part(part_number)
            stored = part_number not in self.failing_parts
            if stored:
                self.parts.setdefault(key, {})[part_number] = body
            return stored
        finally:
            with self.changed:
                self._in_flight -= 1
                self.finished_parts.append(part_number)
                self.changed.notify_all()

    def _target(self, base: str, key: str, size: int) -> Dict[str, Any]:
        if self.part_size is None:
            return {"type": "put", "url": f"{base}objects/{key}", "headers": {"x-amz-meta-key": key}}
        parts = []
        for number, offset in enumerate(range(0, size, self.part_size), start=1):
            parts.append({
                "part_number": number,
                "url": f"{base}objects/{key}?part={number}",
                "offset": offset,
                "size": min(self.part_size, size - offset),
                "headers": {"x-amz-meta-part": str(number)},
            })
        target: Dict[str, Any] = {"type": "multipart", "parts": parts, "complete_url": f"{base}complete/{key}"}
        if self.max_concurrency is not None:
            target["max_concurrency"] = self.max_concurrency
        return target


def _respond(start_response, status, body, content_type="text/plain", headers=None):
    start_response(status, [("Content-Type", content_type), ("Content-Length", str(len(body)))] + (headers or []))
    return [body]


def _stage(staging_directory: str, files: Dict[str, bytes], records: Optional[List[Dict[str, Any]]] = None) -> None:
    """Write files into the staging directory and a manifest naming them, as the job's metadata step does."""
    for name, content in files.items():
        path = os.path.join(staging_directory, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
    if records is None:
        records = [{"kind": "dataset", "uuid": f"uuid-{i}", "path": name} for i, name in enumerate(files)]
    _write_manifest(staging_directory, records)


def _write_manifest(staging_directory: str, records: List[Dict[str, Any]]) -> None:
    os.makedirs(staging_directory, exist_ok=True)
    with open(os.path.join(staging_directory, MANIFEST_NAME), "w") as f:
        for record in records:
            f.write(json.dumps(record) + "\n")


def _executor(**kwds) -> RetryActionExecutor:
    return RetryActionExecutor(interval_start=0.01, interval_step=0.01, interval_max=0.05, **kwds)


def _never_cancelled() -> bool:
    return False


@pytest.fixture
def staging_directory():
    with temp_directory() as directory:
        yield os.path.join(directory, "object_store_staging")


def _serve(galaxy: FakeGalaxy):
    return server_for_test_app(TestApp(galaxy))


def test_each_staged_file_is_uploaded_to_its_target(staging_directory):
    files = {"dataset_a.dat": b"first output\n", "_metadata_files/0/metadata_1.dat": b"index"}
    _stage(staging_directory, files)
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.objects == {"0": files["dataset_a.dat"], "1": files["_metadata_files/0/metadata_1.dat"]}


def test_galaxy_is_asked_for_targets_once_with_each_records_fields_and_size(staging_directory):
    _stage(
        staging_directory,
        {"a.dat": b"12345"},
        records=[{"kind": "extra_file", "uuid": "u1", "extra_dir": "dataset_u1_files", "alt_name": "x", "path": "a.dat"}],
    )
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.targets_requests == [
        {"files": [{"kind": "extra_file", "uuid": "u1", "extra_dir": "dataset_u1_files", "alt_name": "x", "size": 5}]}
    ]


def test_put_target_headers_are_sent(staging_directory):
    # The exact Content-Length presigned PUTs need is checked per transport in client_transport_test.
    _stage(staging_directory, {"a.dat": b"12345"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    (put,) = galaxy.put_environs
    assert put["HTTP_X_AMZ_META_KEY"] == "0"


def test_multipart_target_uploads_each_part_and_completes_with_their_etags(staging_directory):
    content = b"0123456789"
    _stage(staging_directory, {"big.dat": content})
    galaxy = FakeGalaxy(part_size=4)
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.parts["0"] == {1: b"0123", 2: b"4567", 3: b"89"}
    assert [put["HTTP_X_AMZ_META_PART"] for put in galaxy.put_environs] == ["1", "2", "3"]
    assert galaxy.completions["0"] == [
        {"part_number": 1, "etag": '"etag-0-1"'},
        {"part_number": 2, "etag": '"etag-0-2"'},
        {"part_number": 3, "etag": '"etag-0-3"'},
    ]
    assert galaxy.objects["0"] == content


@pytest.mark.parametrize("transport_put_file", put_file_implementations())
def test_parts_answered_without_an_etag_are_reported_without_one(staging_directory, monkeypatch, transport_put_file):
    # Galaxy, not Pulsar, decides whether a part needs an ETag: a store that sends none can't check one.
    monkeypatch.setattr(output_targets, "put_file", transport_put_file)
    content = b"0123456789"
    _stage(staging_directory, {"big.dat": content})
    galaxy = FakeGalaxy(part_size=4, part_etags=False)
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.completions["0"] == [
        {"part_number": 1, "etag": None},
        {"part_number": 2, "etag": None},
        {"part_number": 3, "etag": None},
    ]
    assert galaxy.objects["0"] == content


@pytest.mark.parametrize("part_size", [None, 4])
def test_relative_target_urls_resolve_against_the_targets_url(staging_directory, part_size):
    content = b"0123456789"
    _stage(staging_directory, {"a.dat": content})
    galaxy = FakeGalaxy(part_size=part_size, prefix="/api/jobs/1/staging/outputs", relative_urls=True)
    with _serve(galaxy) as server:
        targets_url = f"{server.application_url}/api/jobs/1/staging/outputs/targets?sig=x"
        upload_outputs(staging_directory, targets_url, _executor(), _never_cancelled)
    assert galaxy.objects == {"0": content}


def test_multipart_target_uploads_up_to_its_max_concurrency_parts_at_once(staging_directory):
    content = b"0123456789ab"
    _stage(staging_directory, {"big.dat": content})
    # Each part's PUT waits until three are in flight, so this completes only if they overlap.
    together = threading.Barrier(3)
    galaxy = FakeGalaxy(part_size=2, max_concurrency=3, on_part=lambda _: together.wait(timeout=5))
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.max_in_flight == 3
    assert galaxy.objects["0"] == content


def test_multipart_target_without_max_concurrency_uploads_one_part_at_a_time(staging_directory):
    # Galaxy versions that don't issue max_concurrency get the uploads they always did.
    content = b"0123456789"
    _stage(staging_directory, {"big.dat": content})
    galaxy = FakeGalaxy(part_size=2, on_part=lambda _: threading.Event().wait(0.05))
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.max_in_flight == 1
    assert galaxy.objects["0"] == content


def test_parts_are_completed_in_part_order_whatever_order_they_finish_in(staging_directory):
    content = b"0123456789"
    _stage(staging_directory, {"big.dat": content})

    def finish_part_1_last(part_number):
        if part_number == 1:
            with galaxy.changed:
                galaxy.changed.wait_for(lambda: len(galaxy.finished_parts) == 2, timeout=5)

    galaxy = FakeGalaxy(part_size=4, max_concurrency=3, on_part=finish_part_1_last)
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.finished_parts[-1] == 1
    assert [part["part_number"] for part in galaxy.completions["0"]] == [1, 2, 3]
    assert galaxy.objects["0"] == content


def test_failed_parts_start_no_others(staging_directory):
    # Every part in flight fails, so no success can start another before Pulsar sees a failure.
    _stage(staging_directory, {"big.dat": b"0123456789ab"})
    galaxy = FakeGalaxy(part_size=2, max_concurrency=2, failing_parts={1, 2})
    with _serve(galaxy) as server:
        with pytest.raises(Exception):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert sorted(galaxy.part_puts) == [1, 2]
    assert galaxy.completions == {}


def test_empty_output_with_a_multipart_target_completes_without_parts(staging_directory):
    _stage(staging_directory, {"empty.dat": b""})
    galaxy = FakeGalaxy(part_size=4, max_concurrency=3)
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.completions == {"0": []}
    assert galaxy.objects == {"0": b""}

def test_failed_upload_is_retried(staging_directory):
    _stage(staging_directory, {"a.dat": b"retried"})
    galaxy = FakeGalaxy(failing_puts=1)
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(max_retries=2), _never_cancelled)
    assert galaxy.objects == {"0": b"retried"}


def test_failed_upload_raises_once_retries_are_exhausted(staging_directory):
    _stage(staging_directory, {"a.dat": b"lost"})
    galaxy = FakeGalaxy(failing_puts=5)
    with _serve(galaxy) as server:
        with pytest.raises(Exception) as exc_info:
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(max_retries=1), _never_cancelled)
    assert http_status_code(exc_info.value) == 502
    assert galaxy.objects == {}


def test_targets_request_times_out_when_galaxy_stalls(staging_directory, monkeypatch):
    # A stalled request has to fail (and be retried) rather than hold the postprocessing slot forever.
    monkeypatch.setattr(output_targets, "GALAXY_REQUEST_TIMEOUT", (1, 1))
    _stage(staging_directory, {"a.dat": b"x"})
    with silent_server() as url:
        with pytest.raises(requests.Timeout):
            upload_outputs(staging_directory, f"{url}/targets", _executor(), _never_cancelled)


def test_targets_request_answered_with_a_redirect_fails(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        with pytest.raises(requests.HTTPError) as exc_info:
            upload_outputs(staging_directory, f"{server.application_url}/redirect", _executor(), _never_cancelled)
    assert http_status_code(exc_info.value) == 302
    assert galaxy.targets_requests == []


# Galaxy signs the URLs it gives Pulsar in their query.
SIGNED_QUERY = "?exp=1&sig=galaxysignature"


def _shown(raised) -> str:
    """The raised error as a log line with its traceback shows it, the errors it was raised from included."""
    return "".join(traceback.format_exception(raised.type, raised.value, raised.tb))


@pytest.mark.parametrize("path", ["/redirect", "/missing"])
def test_targets_request_error_names_the_url_but_not_its_signature(staging_directory, path):
    _stage(staging_directory, {"a.dat": b"x"})
    with _serve(FakeGalaxy()) as server:
        with pytest.raises(requests.HTTPError) as raised:
            upload_outputs(staging_directory, server.application_url + path + SIGNED_QUERY, _executor(), _never_cancelled)
    assert server.application_url + path in str(raised.value)
    assert "galaxysignature" not in _shown(raised)


def test_targets_request_connection_error_leaves_out_the_signature(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    with pytest.raises(requests.ConnectionError) as raised:
        upload_outputs(staging_directory, _url_nothing_listens_on() + SIGNED_QUERY, _executor(), _never_cancelled)
    assert "galaxysignature" not in _shown(raised)


def test_completion_error_names_the_url_but_not_its_signature(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        complete_url = f"{server.application_url}/nowhere/0"
        galaxy.targets_override = [{
            "type": "multipart",
            "parts": [{"part_number": 1, "url": f"{server.application_url}/objects/0?part=1", "offset": 0, "size": 1}],
            "complete_url": complete_url + SIGNED_QUERY,
        }]
        with pytest.raises(requests.HTTPError) as raised:
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert complete_url in str(raised.value)
    assert "galaxysignature" not in _shown(raised)


def _url_nothing_listens_on() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return "http://127.0.0.1:%d/api/jobs/1/staging/outputs/targets" % s.getsockname()[1]


def test_nothing_is_uploaded_without_a_manifest(staging_directory):
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.targets_requests == []


def test_nothing_is_uploaded_for_a_cancelled_job(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), lambda: True)
    assert galaxy.targets_requests == []
    assert galaxy.objects == {}


def _escaping_symlink(staging_directory, outside):
    os.makedirs(staging_directory, exist_ok=True)
    os.symlink(os.path.join(outside, "secret"), os.path.join(staging_directory, "linked.dat"))
    return "linked.dat"


def _symlinked_directory(staging_directory, outside):
    os.makedirs(staging_directory, exist_ok=True)
    os.symlink(outside, os.path.join(staging_directory, "sub"))
    return "sub/secret"


def _directory(staging_directory, outside):
    os.makedirs(os.path.join(staging_directory, "a_directory"))
    return "a_directory"


def _missing(staging_directory, outside):
    return "never_written.dat"


@pytest.mark.parametrize(
    "unsafe_path",
    [
        lambda staging, outside: "../secret",
        lambda staging, outside: os.path.join(outside, "secret"),
        _escaping_symlink,
        _symlinked_directory,
        _directory,
        _missing,
    ],
    ids=["parent", "absolute", "symlink", "symlinked_directory", "directory", "missing"],
)
def test_manifest_path_that_is_not_a_file_inside_the_staging_directory_is_refused(staging_directory, unsafe_path):
    # Pulsar uploads with its own privileges, so the job must not be able to name any other file.
    with temp_directory() as outside:
        with open(os.path.join(outside, "secret"), "wb") as f:
            f.write(b"pulsar's secret")
        _stage(staging_directory, {"ok.dat": b"fine"})
        path = unsafe_path(staging_directory, outside)
        _write_manifest(staging_directory, [{"kind": "dataset", "path": "ok.dat"}, {"kind": "dataset", "path": path}])
        galaxy = FakeGalaxy()
        with _serve(galaxy) as server:
            with pytest.raises(OutputStagingError):
                upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
        assert galaxy.targets_requests == []


def test_staging_directory_that_is_a_symlink_is_refused(staging_directory):
    with temp_directory() as outside:
        _stage(outside, {"secret": b"pulsar's secret"})
        os.symlink(outside, staging_directory)
        galaxy = FakeGalaxy()
        with _serve(galaxy) as server:
            with pytest.raises(OutputStagingError):
                upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
        assert galaxy.targets_requests == []


def _symlinked_manifest(staging_directory, outside):
    with open(os.path.join(outside, "records.jsonl"), "w") as f:
        f.write(json.dumps({"kind": "dataset", "path": "ok.dat", "secret": "from outside"}) + "\n")
    os.symlink(os.path.join(outside, "records.jsonl"), os.path.join(staging_directory, MANIFEST_NAME))


def _fifo_manifest(staging_directory, outside):
    os.mkfifo(os.path.join(staging_directory, MANIFEST_NAME))


@pytest.mark.parametrize("make_manifest", [_symlinked_manifest, _fifo_manifest], ids=["symlink", "fifo"])
def test_manifest_that_is_not_a_regular_file_is_refused(staging_directory, make_manifest):
    # Pulsar would read (and send Galaxy) a file the job points it at, or block on a FIFO.
    with temp_directory() as outside:
        os.makedirs(staging_directory)
        with open(os.path.join(staging_directory, "ok.dat"), "wb") as f:
            f.write(b"fine")
        make_manifest(staging_directory, outside)
        galaxy = FakeGalaxy()
        with _serve(galaxy) as server:
            with pytest.raises(OutputStagingError):
                upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
        assert galaxy.targets_requests == []


@pytest.mark.parametrize(
    "line", ["not json", '{"kind": "dataset"}', '["a.dat"]', ""], ids=["not_json", "no_path", "not_an_object", "blank"]
)
def test_malformed_manifest_line_is_refused(staging_directory, line):
    _stage(staging_directory, {"a.dat": b"x"})
    with open(os.path.join(staging_directory, MANIFEST_NAME), "a") as f:
        f.write(line + "\n")
    with pytest.raises(OutputStagingError):
        upload_outputs(staging_directory, "http://unused.example/targets", _executor(), _never_cancelled)


def test_uploads_stop_once_the_job_is_cancelled(staging_directory):
    _stage(staging_directory, {"a.dat": b"first", "b.dat": b"second"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        # Cancelled once the first output has landed.
        upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), lambda: bool(galaxy.objects))
    assert galaxy.objects == {"0": b"first"}


class _Upload:
    """``upload_outputs`` on its own thread, so that a held upload cannot hang the tests."""

    def __init__(self, staging_directory, targets_url, gate, was_cancelled=_never_cancelled):
        self.error: Optional[BaseException] = None
        # One retry, which a held upload outlasts.
        executor = _executor(max_retries=1, gate=gate)

        def run():
            try:
                upload_outputs(staging_directory, targets_url, executor, was_cancelled)
            except BaseException as e:
                self.error = e

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def finish(self):
        self._thread.join(5)
        assert not self._thread.is_alive(), "the upload is still held"
        if self.error:
            raise self.error


class _Outage:
    """Fails the first requests a patched function makes, as if nothing answered them."""

    def __init__(self, monkeypatch, name, failures):
        self.attempts = 0
        request = getattr(output_targets, name)

        def fail_then_request(*args, **kwds):
            self.attempts += 1
            if self.attempts <= failures:
                raise requests.ConnectionError("unreachable")
            return request(*args, **kwds)

        monkeypatch.setattr(output_targets, name, fail_then_request)


@pytest.mark.parametrize("part_size,request_name", [
    (None, "_request_targets"),
    (None, "put_file"),
    (4, "put_file"),
    (4, "_complete"),
], ids=["targets", "put", "part", "complete"])
def test_each_request_waits_out_an_outage_of_its_host(staging_directory, monkeypatch, part_size, request_name):
    _stage(staging_directory, {"a.dat": b"held"})
    outage = _Outage(monkeypatch, request_name, failures=5)
    gate = StagingGate(failure_threshold=2, probe_interval=.01, poll_interval=.001)
    galaxy = FakeGalaxy(part_size=part_size)
    with _serve(galaxy) as server:
        _Upload(staging_directory, f"{server.application_url}/targets", gate).finish()
    assert outage.attempts == 6
    assert galaxy.objects == {"0": b"held"}


def test_object_store_outage_does_not_hold_transfers_to_galaxy(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    store_url = _url_nothing_listens_on()
    galaxy = FakeGalaxy()
    galaxy.targets_override = [{"type": "put", "url": store_url}]
    cancelled = threading.Event()
    gate = StagingGate(failure_threshold=1, probe_interval=60, poll_interval=.001)
    with _serve(galaxy) as server:
        targets_url = f"{server.application_url}/targets"
        store, galaxy_host = (staging_target(output_targets._Request(url)) for url in (store_url, targets_url))
        upload = _Upload(staging_directory, targets_url, gate, cancelled.is_set)
        wait_for(lambda: gate.circuit_open(store), "the object store's circuit to open")
        assert not gate.circuit_open(galaxy_host)
        cancelled.set()
        upload.finish()


@pytest.mark.parametrize("part_size,request_name", [
    (None, "_request_targets"),
    (None, "put_file"),
    (4, "put_file"),
    (4, "_complete"),
], ids=["targets", "put", "part", "complete"])
def test_job_cancelled_while_a_request_is_held_stops_without_an_error(
    staging_directory, monkeypatch, part_size, request_name
):
    _stage(staging_directory, {"a.dat": b"held"})
    outage = _Outage(monkeypatch, request_name, failures=1)
    cancelled = threading.Event()
    gate = StagingGate(failure_threshold=1, probe_interval=60, poll_interval=.001)
    galaxy = FakeGalaxy(part_size=part_size)
    with _serve(galaxy) as server:
        targets_url = f"{server.application_url}/targets"
        upload = _Upload(staging_directory, targets_url, gate, cancelled.is_set)
        host = staging_target(output_targets._Request(targets_url))
        wait_for(lambda: gate.circuit_open(host), "the circuit to open")
        cancelled.set()
        upload.finish()
    assert outage.attempts == 1
    assert galaxy.objects == {}


def test_targets_that_do_not_match_the_files_are_refused(staging_directory):
    _stage(staging_directory, {"a.dat": b"x", "b.dat": b"y"})
    galaxy = FakeGalaxy()
    galaxy.targets_override = [{"type": "put", "url": "http://unused.example/objects/0"}]
    with _serve(galaxy) as server:
        with pytest.raises(OutputStagingError):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.objects == {}


@pytest.mark.parametrize(
    "parts",
    [
        [{"part_number": 1, "offset": 0, "size": 4}],
        [{"part_number": 1, "offset": 0, "size": 4}, {"part_number": 2, "offset": 5, "size": 5}],
        [{"part_number": 1, "offset": 0, "size": 6}, {"part_number": 2, "offset": 4, "size": 6}],
    ],
    ids=["short", "gap", "overlap"],
)
def test_multipart_target_whose_parts_do_not_cover_the_file_is_refused(staging_directory, parts):
    _stage(staging_directory, {"big.dat": b"0123456789"})
    galaxy = FakeGalaxy()
    galaxy.targets_override = [{
        "type": "multipart",
        "parts": [{**part, "url": "http://unused.example/objects/0"} for part in parts],
        "complete_url": "http://unused.example/complete/0",
    }]
    with _serve(galaxy) as server:
        with pytest.raises(OutputStagingError):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)


@pytest.mark.parametrize("max_concurrency", [0, -1, "3", 1.5, True, None])
def test_multipart_target_with_an_invalid_max_concurrency_is_refused(staging_directory, max_concurrency):
    _stage(staging_directory, {"big.dat": b"0123456789"})
    galaxy = FakeGalaxy()
    galaxy.targets_override = [{
        "type": "multipart",
        "parts": [{"part_number": 1, "offset": 0, "size": 10, "url": "http://unused.example/objects/0?part=1"}],
        "complete_url": "http://unused.example/complete/0",
        "max_concurrency": max_concurrency,
    }]
    with _serve(galaxy) as server:
        with pytest.raises(OutputStagingError):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)

def test_unknown_target_type_is_refused(staging_directory):
    _stage(staging_directory, {"a.dat": b"x"})
    galaxy = FakeGalaxy()
    galaxy.targets_override = [{"type": "carrier_pigeon", "url": "http://unused.example/objects/0"}]
    with _serve(galaxy) as server:
        with pytest.raises(OutputStagingError):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)


def _part(number, offset, size):
    return {"part_number": number, "offset": offset, "size": size, "url": f"http://unused.example/objects/1?part={number}"}


@pytest.mark.parametrize(
    "bad_target",
    [
        {"type": "put"},
        {"type": "multipart", "parts": [_part(1, 0, 2)]},
        {"type": "multipart", "parts": "no", "complete_url": "http://unused.example/complete/1"},
        {"type": "multipart", "parts": [{"part_number": 1, "offset": 0, "size": 2}], "complete_url": "http://unused.example/complete/1"},
        {"type": "multipart", "parts": [{**_part(1, 0, 2), "part_number": None}], "complete_url": "http://unused.example/complete/1"},
        {"type": "multipart", "parts": [_part(1, 0, 1), _part(1, 1, 1)], "complete_url": "http://unused.example/complete/1"},
        {"type": "multipart", "parts": [], "complete_url": "http://unused.example/complete/1"},
        {
            "type": "multipart",
            "parts": [_part(1, 0, 2)],
            "complete_url": "http://unused.example/complete/1",
            "max_concurrency": 0,
        },
        {"type": "put", "url": "http://unused.example/objects/1", "headers": "x-amz-acl: private"},
        {
            "type": "multipart",
            "parts": [{**_part(1, 0, 2), "headers": {"x-amz-meta-part": 1}}],
            "complete_url": "http://unused.example/complete/1",
        },
    ],
    ids=[
        "put_without_url",
        "no_complete_url",
        "parts_not_a_list",
        "part_without_url",
        "part_without_number",
        "repeated_part_number",
        "no_parts_for_a_non_empty_output",
        "invalid_max_concurrency",
        "headers_not_a_mapping",
        "part_header_not_a_string",
    ],
)
def test_every_target_is_checked_before_anything_is_uploaded(staging_directory, bad_target):
    # A bad second target must not leave the first output uploaded, nor fail with a bare KeyError.
    _stage(staging_directory, {"a.dat": b"x", "b.dat": b"yy"})
    galaxy = FakeGalaxy()
    with _serve(galaxy) as server:
        galaxy.targets_override = [{"type": "put", "url": f"{server.application_url}/objects/0"}, bad_target]
        with pytest.raises(OutputStagingError):
            upload_outputs(staging_directory, f"{server.application_url}/targets", _executor(), _never_cancelled)
    assert galaxy.objects == {}


def _job_directory(root: str, targets_url: Optional[str], output_files: Optional[List[str]] = None) -> JobDirectory:
    """A job launched with remote extended metadata: Galaxy expects no output files back but ``output_files``."""
    job_directory = JobDirectory(root, "1")
    job_directory.setup()
    client_directory = os.path.join(root, "galaxy")
    os.makedirs(os.path.join(client_directory, "metadata"))
    remote_staging: Dict[str, Any] = {
        "action_mapper": {"default_action": "remote_copy"},
        "client_outputs": {
            "working_directory": os.path.join(client_directory, "working"),
            "metadata_directory": os.path.join(client_directory, "metadata"),
            "job_directory": client_directory,
            "output_files": output_files or [],
        },
    }
    if targets_url:
        remote_staging["output_targets_url"] = targets_url
    job_directory.store_metadata("launch_config", {"remote_staging": remote_staging})
    return job_directory


def test_postprocess_uploads_outputs_when_galaxy_issued_a_targets_url():
    galaxy = FakeGalaxy()
    with temp_directory() as root, _serve(galaxy) as server:
        job_directory = _job_directory(root, f"{server.application_url}/targets")
        _stage(job_directory.object_store_staging_directory(), {"a.dat": b"output"})
        postprocess(job_directory, _executor(), _never_cancelled)
    assert galaxy.objects == {"0": b"output"}


def test_postprocess_reports_failure_when_outputs_cannot_be_uploaded_and_still_collects_the_others():
    galaxy = FakeGalaxy(failing_puts=5, put_status="403 Forbidden")
    with temp_directory() as root, _serve(galaxy) as server:
        collected = os.path.join(root, "galaxy", "outputs", "regular.dat")
        job_directory = _job_directory(root, f"{server.application_url}/targets", output_files=[collected])
        with open(job_directory.calculate_path("regular.dat", "output"), "wb") as f:
            f.write(b"regular output")
        _stage(job_directory.object_store_staging_directory(), {"a.dat": b"output"})
        with pytest.raises(StagingFailure, match="Failed to transfer outputs"):
            postprocess(job_directory, _executor(), _never_cancelled)
        with open(collected, "rb") as f:
            assert f.read() == b"regular output"


def test_postprocess_metrics_count_the_outputs_uploaded_to_targets():
    outputs = {"a.dat": b"output", "dataset_a_files/b.dat": b"its extra file"}
    galaxy = FakeGalaxy(part_size=4)
    with temp_directory() as root, _serve(galaxy) as server:
        job_directory = _job_directory(root, f"{server.application_url}/targets")
        _stage(job_directory.object_store_staging_directory(), outputs)
        postprocess(job_directory, _executor(), _never_cancelled)
        metrics_path = job_directory.calculate_path(transfer_metrics_file_name(POSTPROCESS), "metadata")
        with open(metrics_path) as f:
            recorded = json.load(f)
    assert (recorded["files"], recorded["bytes"]) == (2, sum(len(content) for content in outputs.values()))


def test_postprocess_leaves_staged_files_alone_without_a_targets_url():
    with temp_directory() as root:
        job_directory = _job_directory(root, None)
        staging_directory = job_directory.object_store_staging_directory()
        _stage(staging_directory, {"a.dat": b"output"})
        postprocess(job_directory, _executor(), _never_cancelled)
        assert sorted(os.listdir(staging_directory)) == ["a.dat", MANIFEST_NAME]
