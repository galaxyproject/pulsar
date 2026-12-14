import contextlib
import logging
import os
import socket
import threading
import traceback
from pathlib import Path
from tempfile import NamedTemporaryFile
from unittest import mock
from uuid import uuid4

import pytest
import requests as requests_module
from simplejobfiles.app import JobFilesApp
from webtest import TestApp

from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.transport import (
    curl as curl_transport,
    get_transport,
    requests as requests_transport,
)
from pulsar.client.transport.curl import (
    get_file,
    post_file,
    PycurlTransport,
)
from pulsar.client.transport.requests import (
    get_file as requests_get_file,
    post_file as requests_post_file,
)
from pulsar.client.transport.standard import UrllibTransport
from pulsar.client.transport.transient import (
    http_status_code,
    is_transient_http_error,
)
from pulsar.client.transport.tus import find_tus_endpoint
from pulsar.managers.util.retry import RetryActionExecutor
from .test_utils import (
    files_server,
    put_file_implementations,
    server_for_test_app,
    silent_server,
    skip_unless_module,
    temp_directory,
)


def test_urllib_transports():
    _test_transport(UrllibTransport())


@skip_unless_module("pycurl")
def test_pycurl_transport():
    _test_transport(PycurlTransport())


def test_curl_object_is_closed():
    curl = mock.Mock()
    with mock.patch.object(curl_transport, "_new_curl_object", return_value=curl):
        with curl_transport._curl_object_for_url("https://example.org") as opened:
            assert opened is curl

    curl.close.assert_called_once_with()


def test_curl_object_is_closed_on_error():
    curl = mock.Mock()
    with mock.patch.object(curl_transport, "_new_curl_object", return_value=curl):
        try:
            with curl_transport._curl_object_for_url("https://example.org"):
                raise RuntimeError("test error")
        except RuntimeError:
            pass

    curl.close.assert_called_once_with()


def test_requests_download_response_is_closed(tmp_path):
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"downloaded"]
    with mock.patch.object(requests_transport.requests, "get", return_value=response):
        requests_transport.get_file("https://example.org", tmp_path / "output")

    response.__exit__.assert_called_once()


def test_requests_download_response_is_closed_on_error(tmp_path):
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.raise_for_status.side_effect = requests_module.HTTPError("test error")
    with mock.patch.object(requests_transport.requests, "get", return_value=response):
        try:
            requests_transport.get_file("https://example.org", tmp_path / "output")
        except requests_module.HTTPError:
            pass

    response.__exit__.assert_called_once()


@contextlib.contextmanager
def path_to_get_fixture(directory):
    path = Path(directory, f"test_for_GET_{uuid4()!s}")
    path.write_text(" Test123 ")
    path.chmod(0o755)
    yield path
    os.remove(path)


def _test_transport(transport):
    with files_server() as (server, directory):
        server_url = server.application_url
        with path_to_get_fixture(directory) as path:
            request_url = f"{server_url}?path={path}"

            # Testing simple get
            response = transport.execute(request_url, data=None)
            assert response.find(b"Test123") >= 0

        with path_to_get_fixture(directory) as path:
            request_url = f"{server_url}?path={path}"

            # Testing writing to output file
            temp_file = NamedTemporaryFile(delete=True)
            output_path = temp_file.name
            temp_file.close()
            response = transport.execute(request_url, data=None, output_path=output_path)
            assert open(output_path).read().find("Test123") >= 0


@skip_unless_module("pycurl")
def test_curl_put_get():
    with files_server() as (server, directory), path_to_get_fixture(directory) as path:
        server_url = server.application_url
        path = Path(directory, f"test_for_curl_io_{uuid4()!s}")
        request_url = f"{server_url}?path={path!s}"

        input = os.path.join(directory, f"test_for_curl_io_input_{uuid4()!s}")
        output = os.path.join(directory, f"test_for_curl_io_output_{uuid4()!s}")
        open(input, "w").write("helloworld")

        post_file(request_url, input)
        get_file(request_url, output)
        assert open(output).read() == "helloworld"


class _RedirectApp:
    """WSGI app that answers every request with a redirect to ``location``,
    carrying a body so a transport that saves redirect bodies is caught."""

    def __init__(self, location=None, status="302 Found"):
        self.location = location
        self.status = status
        self.requests = 0

    def __call__(self, environ, start_response):
        self.requests += 1
        start_response(self.status, [("Location", self.location), ("Content-Type", "text/plain")])
        return [b"redirect body"]


def test_urllib_does_not_send_headers_to_redirect_target():
    tokens = []

    def target_app(environ, start_response):
        tokens.append(environ.get("HTTP_X_PULSAR_PRIVATE_TOKEN"))
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"target"]

    with server_for_test_app(TestApp(target_app)) as target:
        with server_for_test_app(TestApp(_RedirectApp(target.application_url))) as redirector:
            response = UrllibTransport().execute(
                redirector.application_url, headers={"X-Pulsar-Private-Token": "testtoken"}
            )
    assert response == b"target"
    # server_for_test_app polls the server without a token until it is up, so look at every request.
    assert tokens and not any(tokens)


def _assert_get_file_follows_redirect(get_file_impl):
    with files_server() as (server, directory), path_to_get_fixture(directory) as path:
        target = f"{server.application_url}?path={path}"
        with server_for_test_app(TestApp(_RedirectApp(target))) as redirector:
            output = Path(directory, f"out_{uuid4()}")
            get_file_impl(redirector.application_url, str(output))
            assert output.read_text() == " Test123 "


@skip_unless_module("pycurl")
def test_curl_get_file_follows_redirect():
    _assert_get_file_follows_redirect(get_file)


def test_requests_get_file_follows_redirect():
    _assert_get_file_follows_redirect(requests_get_file)


@skip_unless_module("pycurl")
def test_curl_get_file_redirect_loop_fails(tmp_path):
    app = _RedirectApp()
    with server_for_test_app(TestApp(app)) as redirector:
        app.location = redirector.application_url
        with pytest.raises(PulsarClientTransportError) as excinfo:
            get_file(redirector.application_url, str(tmp_path / "out"))
    assert excinfo.value.transport_code == curl_transport.pycurl.E_TOO_MANY_REDIRECTS
    # The original request plus MAX_REDIRECTS followed - not libcurl's much higher default.
    assert app.requests == curl_transport.MAX_REDIRECTS + 1


def test_get_size_follows_redirect():
    # Not files_server(): CI's external job files container predates HEAD support.
    with temp_directory() as directory, path_to_get_fixture(directory) as path, \
            server_for_test_app(TestApp(JobFilesApp(directory))) as server:
        target = f"{server.application_url}?path={path}"
        with server_for_test_app(TestApp(_RedirectApp(target))) as redirector:
            assert curl_transport.get_size(redirector.application_url) == len(" Test123 ")


class _StallingHeadApp:
    """WSGI app that holds every HEAD request open without answering until
    ``release`` is set, like a proxy that accepted the connection and hung."""

    def __init__(self):
        self.release = threading.Event()

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "HEAD":
            self.release.wait(10)
        start_response("200 OK", [("Content-Length", "9")])
        return [b" Test123 "]


def test_curl_get_file_times_out_sizing_a_partial_download(tmp_path):
    """Resuming a partial download starts with a HEAD request. A HEAD that never
    gets an answer has to time out and be retried, not block the staging action."""
    app = _StallingHeadApp()
    output = tmp_path / "out"
    output.write_bytes(b" Tes")  # partial download left by an earlier attempt
    with server_for_test_app(TestApp(app)) as server:
        try:
            with mock.patch.object(curl_transport, "GET_SIZE_TIMEOUT", 0.5):
                with pytest.raises(requests_module.Timeout) as exc_info:
                    curl_transport.get_file(server.application_url, str(output))
        finally:
            app.release.set()
    assert is_transient_http_error(exc_info.value)


@skip_unless_module("pycurl")
def test_curl_get_file_resume_against_server_ignoring_range():
    """A server that ignores Range answers a resumed request with the whole
    file (200, not 206); that body must replace the partial prefix, not be
    appended to it."""
    with temp_directory() as directory, path_to_get_fixture(directory) as path:
        # Like Galaxy's job-files API: repeat downloads allowed, Range ignored.
        app = JobFilesApp(directory, allow_multiple_downloads=True)
        with server_for_test_app(TestApp(app)) as server:
            output = Path(directory, f"out_{uuid4()}")
            output.write_text(" Tes")  # partial download left by an earlier attempt
            get_file(f"{server.application_url}?path={path}", str(output))
            assert output.read_text() == " Test123 "


class _RangeRefusingApp:
    """WSGI app serving ``contents`` that answers every Range request with 416, while
    reporting ``reported_size`` to HEAD - like a remote file that changed under a
    partial download."""

    def __init__(self, contents, reported_size=None):
        self.contents = contents
        self.reported_size = len(contents) if reported_size is None else reported_size

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "HEAD":
            start_response("200 OK", [("Content-Length", str(self.reported_size))])
            return [b""]
        if "HTTP_RANGE" in environ:
            start_response("416 Range Not Satisfiable", [("Content-Range", f"bytes */{len(self.contents)}")])
            return [b""]
        start_response("200 OK", [("Content-Length", str(len(self.contents)))])
        return [self.contents]


@skip_unless_module("pycurl")
def test_curl_get_file_restarts_when_partial_file_is_larger_than_remote(tmp_path):
    with server_for_test_app(TestApp(_RangeRefusingApp(b" Test123 "))) as server:
        output = tmp_path / "out"
        output.write_bytes(b" Test123 plus bytes from a previous, larger version")
        get_file(server.application_url, str(output))
        assert output.read_bytes() == b" Test123 "


@skip_unless_module("pycurl")
def test_curl_get_file_restarts_when_server_refuses_the_resume_range(tmp_path):
    # HEAD claims more is left, but the file has since shrunk, so the resumed range is refused.
    with server_for_test_app(TestApp(_RangeRefusingApp(b" Test123 ", reported_size=100))) as server:
        output = tmp_path / "out"
        output.write_bytes(b" Tes")
        get_file(server.application_url, str(output))
        assert output.read_bytes() == b" Test123 "


class _RangeServingApp:
    """WSGI app serving ``contents`` that answers HEAD and honours Range, like
    an object store a staging URL redirects to."""

    def __init__(self, contents):
        self.contents = contents

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "HEAD":
            start_response("200 OK", [("Content-Length", str(len(self.contents)))])
            return [b""]
        range_header = environ.get("HTTP_RANGE")
        if range_header:
            start = int(range_header[len("bytes="):].rstrip("-"))
            body = self.contents[start:]
            start_response("206 Partial Content", [
                ("Content-Length", str(len(body))),
                ("Content-Range", f"bytes {start}-{len(self.contents) - 1}/{len(self.contents)}"),
            ])
            return [body]
        start_response("200 OK", [("Content-Length", str(len(self.contents)))])
        return [self.contents]


@skip_unless_module("pycurl")
def test_curl_get_file_retry_after_error_response_keeps_error_body_out(tmp_path):
    contents = b"line 1\nline 2\nline 3\n" * 10
    flaky = _FlakyApp(_RangeServingApp(contents), fail_count=1)
    with server_for_test_app(TestApp(flaky)) as server:
        output = tmp_path / "out"
        executor = RetryActionExecutor(max_retries=1, interval_start=0.01, interval_step=0.01, interval_max=0.05)
        executor.execute(lambda: get_file(server.application_url, str(output)), "curl-transient-test")
        assert output.read_bytes() == contents


# The credentials Galaxy puts in the queries of the URLs it gives Pulsar: its job key, the
# signatures of its staging URLs, and those of presigned object store URLs.
CREDENTIALS = ("jobkeysecret", "stagingsignature", "presignedsignature")
CREDENTIALS_QUERY = "?path=/data/input.dat&job_key=jobkeysecret&sig=stagingsignature&X-Amz-Signature=presignedsignature"


def _assert_names_the_url_but_not_its_query(text, url):
    assert url in text
    for credential in CREDENTIALS:
        assert credential not in text
    assert "path=/data/input.dat" not in text


def _shown(raised):
    """The raised error as a log line with its traceback shows it, the errors it was raised from included."""
    return "".join(traceback.format_exception(raised.type, raised.value, raised.tb))


def _url_nothing_listens_on():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return "http://127.0.0.1:%d/api/jobs/1/files" % s.getsockname()[1]


class _HeadRefusingApp:
    """WSGI app serving ``contents`` that refuses HEAD, so a partial download cannot be sized."""

    def __init__(self, contents):
        self.contents = contents

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "HEAD":
            start_response("403 Forbidden", [("Content-Length", "0")])
            return [b""]
        start_response("200 OK", [("Content-Length", str(len(self.contents)))])
        return [self.contents]


class _NoContentLengthHeadApp(_HeadRefusingApp):
    """WSGI app serving ``contents`` whose HEAD response has no Content-Length, so a partial download cannot be sized."""

    def __call__(self, environ, start_response):
        if environ["REQUEST_METHOD"] == "HEAD":
            start_response("200 OK", [])
            # Not a list, which waitress would give a Content-Length.
            return iter([b""])
        return super().__call__(environ, start_response)


@skip_unless_module("pycurl")
@pytest.mark.parametrize(
    "app",
    [
        # Logs the URL as the transfer resumes, and again as it restarts.
        _RangeRefusingApp(b" Test123 ", reported_size=100),
        _HeadRefusingApp(b" Test123 "),
        _NoContentLengthHeadApp(b" Test123 "),
    ],
    ids=["resume-refused", "head-refused", "head-without-content-length"],
)
def test_curl_logs_name_the_url_but_not_its_query(tmp_path, caplog, app):
    # A resubmitted job's URLs still work: a log line holding one would let its reader fetch the job's files.
    with server_for_test_app(TestApp(app)) as server:
        output = tmp_path / "out"
        output.write_bytes(b" Tes")
        with caplog.at_level(logging.INFO, logger=curl_transport.__name__):
            get_file(server.application_url + CREDENTIALS_QUERY, str(output))
    assert output.read_bytes() == b" Test123 "
    assert caplog.records
    for record in caplog.records:
        _assert_names_the_url_but_not_its_query(record.getMessage(), server.application_url)


@skip_unless_module("pycurl")
def test_curl_get_file_error_names_the_url_but_not_its_query(tmp_path):
    with files_server() as (server, directory):
        with pytest.raises(PulsarClientTransportError) as raised:
            get_file(server.application_url + CREDENTIALS_QUERY, str(tmp_path / "out"))
    _assert_names_the_url_but_not_its_query(str(raised.value), server.application_url)


@skip_unless_module("pycurl")
def test_curl_post_file_error_names_the_url_but_not_its_query(tmp_path):
    local_file = tmp_path / "local"
    local_file.write_bytes(b"output")
    with files_server() as (server, directory):
        with pytest.raises(PulsarClientTransportError) as raised:
            post_file(server.application_url + CREDENTIALS_QUERY, str(local_file))
    _assert_names_the_url_but_not_its_query(str(raised.value), server.application_url)


@skip_unless_module("pycurl")
def test_curl_post_file_of_a_missing_file_names_the_url_but_not_its_query(tmp_path):
    url = "http://galaxy.example/api/jobs/1/files"
    with pytest.raises(FileNotFoundError) as raised:
        post_file(url + CREDENTIALS_QUERY, str(tmp_path / "missing"))
    _assert_names_the_url_but_not_its_query(str(raised.value), url)


@skip_unless_module("pycurl")
def test_curl_get_file_retry_connection_error_names_the_url_but_not_its_query(tmp_path):
    # A failed attempt leaves its output file behind, so the retry first sizes it with a HEAD
    # request, whose error requests raises.
    output = tmp_path / "out"
    output.write_bytes(b"")
    url = _url_nothing_listens_on()
    with pytest.raises(requests_module.ConnectionError) as raised:
        get_file(url + CREDENTIALS_QUERY, str(output))
    # Still retried.
    assert is_transient_http_error(raised.value)
    # requests names the URL's path, and its query, but not its host.
    _assert_names_the_url_but_not_its_query(_shown(raised), "/api/jobs/1/files")


@pytest.mark.parametrize("transfer", ["get", "post"])
def test_requests_http_error_names_the_url_but_not_its_query(tmp_path, transfer):
    local_file = tmp_path / "local"
    local_file.write_bytes(b"output")
    with files_server() as (server, directory):
        url = server.application_url + CREDENTIALS_QUERY
        with pytest.raises(requests_module.HTTPError) as raised:
            if transfer == "get":
                requests_get_file(url, str(tmp_path / "out"))
            else:
                requests_post_file(url, str(local_file))
    # Still classified by its status code.
    assert raised.value.response.status_code == 500
    _assert_names_the_url_but_not_its_query(_shown(raised), server.application_url)


@pytest.mark.parametrize("fragment", ["", "#fragment"], ids=["plain", "with-fragment"])
def test_requests_connection_error_names_the_url_but_not_its_query(tmp_path, fragment):
    # requests sends no fragment, so its error shows the query without one.
    url = _url_nothing_listens_on()
    with pytest.raises(requests_module.ConnectionError) as raised:
        requests_get_file(url + CREDENTIALS_QUERY + fragment, str(tmp_path / "out"))
    assert is_transient_http_error(raised.value)
    _assert_names_the_url_but_not_its_query(_shown(raised), "/api/jobs/1/files")


class _SigningRedirectApp:
    """WSGI app that redirects to its URL with a signature added to the query, then refuses that."""

    def __call__(self, environ, start_response):
        query = environ["QUERY_STRING"]
        if "X-Amz-Signature" in query:
            start_response("403 Forbidden", [("Content-Length", "0")])
        else:
            start_response("302 Found", [("Location", f"/?{query}&X-Amz-Signature=presignedsignature"), ("Content-Length", "0")])
        return [b""]


def test_requests_error_after_redirect_to_a_longer_query_names_neither_query(tmp_path):
    # The query redirected to starts with the one asked for: removing the shorter one first
    # would leave the signature behind.
    query = "?path=/data/input.dat&job_key=jobkeysecret"
    with server_for_test_app(TestApp(_SigningRedirectApp())) as server:
        with pytest.raises(requests_module.HTTPError) as raised:
            requests_get_file(server.application_url + query, str(tmp_path / "out"))
    assert raised.value.response.status_code == 403
    _assert_names_the_url_but_not_its_query(_shown(raised), server.application_url)


def test_urllib_status_code():
    """The urllib transport must surface the HTTP status code on the raised
    PulsarClientTransportError so retry classifiers can read it."""
    with files_server() as (server, directory):
        server_url = server.application_url
        absent_path = os.path.join(directory, f"test_for_GET_absent_{uuid4()!s}")
        request_url = f"{server_url}?path={absent_path}"
        try:
            UrllibTransport().execute(request_url, data=None)
        except PulsarClientTransportError as exc:
            assert isinstance(exc.transport_code, int) and exc.transport_code >= 400, (
                f"transport_code should hold the HTTP status, got {exc.transport_code!r}"
            )
        else:
            raise AssertionError("urllib transport did not raise on missing file")


def test_curl_status_code():
    with files_server() as (server, directory):
        server_url = server.application_url
        path = os.path.join(directory, f"test_for_GET_absent_{uuid4()!s}")
        request_url = f"{server_url}?path={path}"
        try:
            get_file(request_url, os.path.join(directory, "test"))
        except PulsarClientTransportError as exc:
            assert isinstance(exc.transport_code, int) and exc.transport_code >= 400, (
                f"transport_code should hold the HTTP status, got {exc.transport_code!r}"
            )
        else:
            raise AssertionError("curl get_file did not raise on missing file")

        post_request_url = "{}?path={}".format(server_url, "/usr/bin/cow")
        try:
            post_file(post_request_url, os.path.join(directory, "test"))
        except PulsarClientTransportError as exc:
            assert isinstance(exc.transport_code, int) and exc.transport_code >= 400, (
                f"transport_code should hold the HTTP status, got {exc.transport_code!r}"
            )
        else:
            raise AssertionError("curl post_file did not raise on error response")


class _FlakyApp:
    """WSGI middleware that returns ``status`` for the first ``fail_count``
    requests, then delegates to the wrapped app."""

    def __init__(self, app, fail_count, status="502 Bad Gateway"):
        self.app = app
        self.fail_count = fail_count
        self.status = status
        self.attempts = 0

    def __call__(self, environ, start_response):
        self.attempts += 1
        if self.attempts <= self.fail_count:
            start_response(self.status, [("Content-Type", "text/html")])
            return [b"<html><body><h1>" + self.status.encode() + b"</h1></body></html>"]
        return self.app(environ, start_response)


def test_requests_status_code():
    with files_server() as (server, directory):
        server_url = server.application_url
        absent_path = os.path.join(directory, f"test_for_GET_absent_{uuid4()!s}")
        request_url = f"{server_url}?path={absent_path}"
        # Use a uuid in the output name: in CI, `directory` is the shared
        # /tmp served by the simplejobfiles container, so a fixed name like
        # "test" can collide with leftovers from prior runs and break the
        # "no file written on error" assertion below.
        output_path = os.path.join(directory, f"out_{uuid4()}")
        try:
            requests_get_file(request_url, output_path)
        except requests_module.HTTPError:
            pass
        else:
            raise AssertionError("requests get_file did not raise on missing file")
        assert not os.path.exists(output_path), "requests get_file created file on error response"


@skip_unless_module("requests_toolbelt")
def test_requests_post_status_code():
    with files_server() as (server, directory):
        server_url = server.application_url
        # /usr/bin/cow is read-only territory — the server will reject the upload.
        post_request_url = "{}?path={}".format(server_url, "/usr/bin/cow")
        source_file = os.path.join(directory, f"src_{uuid4()}")
        Path(source_file).write_text("payload")
        try:
            requests_post_file(post_request_url, source_file)
        except requests_module.HTTPError:
            pass
        else:
            raise AssertionError("requests post_file did not raise on error response")


def test_requests_transient_failure_recovers_with_retry():
    """Issue #443: a transient nginx 502 must surface as an exception so the
    surrounding RetryActionExecutor can retry and eventually succeed."""
    fail_count = 2
    with temp_directory() as directory:
        served = Path(directory) / f"served_{uuid4()}"
        served.write_text("recovered_content")

        flaky = _FlakyApp(JobFilesApp(directory), fail_count=fail_count)
        with server_for_test_app(TestApp(flaky)) as server:
            request_url = f"{server.application_url}?path={served!s}"
            output_path = os.path.join(directory, "downloaded")

            executor = RetryActionExecutor(
                max_retries=fail_count + 1,
                interval_start=0.01,
                interval_step=0.01,
                interval_max=0.05,
            )
            executor.execute(
                lambda: requests_get_file(request_url, output_path),
                "transient-test",
            )

            assert flaky.attempts == fail_count + 1
            assert open(output_path).read() == "recovered_content"


def test_requests_persistent_failure_exhausts_retries():
    """If 502s never resolve, the retry layer must give up with HTTPError —
    not a silent success leaving an HTML-corrupted file behind."""
    max_retries = 2
    with temp_directory() as directory:
        served = Path(directory) / f"served_{uuid4()}"
        served.write_text("never_served")

        flaky = _FlakyApp(JobFilesApp(directory), fail_count=10)
        with server_for_test_app(TestApp(flaky)) as server:
            request_url = f"{server.application_url}?path={served!s}"
            output_path = os.path.join(directory, "downloaded")

            executor = RetryActionExecutor(
                max_retries=max_retries,
                interval_start=0.01,
                interval_step=0.01,
                interval_max=0.05,
            )
            try:
                executor.execute(
                    lambda: requests_get_file(request_url, output_path),
                    "exhaust-test",
                )
            except requests_module.HTTPError:
                pass
            else:
                raise AssertionError("HTTPError should have propagated after retry exhaustion")

            assert flaky.attempts == max_retries + 1
            assert not os.path.exists(output_path), "no file should have been written"


def test_permanent_4xx_fails_fast_under_executor():
    """A 404 must NOT be retried — retrying client errors wastes time and
    delays job failure. The executor's should_retry predicate (default
    is_transient_http_error) should let the HTTPError bubble on first hit."""
    max_retries = 5
    with temp_directory() as directory:
        flaky = _FlakyApp(JobFilesApp(directory), fail_count=10, status="404 Not Found")
        with server_for_test_app(TestApp(flaky)) as server:
            request_url = "{}?path={}".format(server.application_url, str(Path(directory) / "x"))
            output_path = os.path.join(directory, "downloaded")

            executor = RetryActionExecutor(
                max_retries=max_retries,
                interval_start=0.01,
                interval_step=0.01,
                interval_max=0.05,
                should_retry=is_transient_http_error,
            )
            try:
                executor.execute(
                    lambda: requests_get_file(request_url, output_path),
                    "permanent-404-test",
                )
            except requests_module.HTTPError:
                pass
            else:
                raise AssertionError("404 HTTPError should have propagated immediately")

            assert flaky.attempts == 1, (
                f"4xx must not be retried, but the server saw {flaky.attempts} attempts"
            )


@skip_unless_module("pycurl")
def test_curl_problems():
    with files_server() as (server, directory):
        server_url = server.application_url
        path = os.path.join(directory, f"test_for_GET_invalidinput_{uuid4()!s}")
        request_url = f"{server_url}?path={path}"
        exception_raised = False
        try:
            # Valid destination but the file to post doesn't exist.
            post_file(request_url, os.path.join(directory, f"test-{uuid4()!s}"))
        except Exception:
            exception_raised = True
        assert exception_raised


def test_find_tus_endpoint():
    galaxy_endpoint = "http://subdomain.galaxy.org/prefix/api/jobs/1231sdfsq23e/files?job_key=34"
    tus_endpoint = find_tus_endpoint(galaxy_endpoint)
    assert tus_endpoint == "http://subdomain.galaxy.org/prefix/api/job_files/resumable_upload?job_key=34"


def test_get_transport():
    assert type(get_transport(None, FakeOsModule("1"))) is PycurlTransport
    assert type(get_transport(None, FakeOsModule("TRUE"))) is PycurlTransport
    assert type(get_transport(None, FakeOsModule("0"))) is UrllibTransport
    assert type(get_transport('urllib', FakeOsModule("TRUE"))) is UrllibTransport
    assert type(get_transport('curl', FakeOsModule("TRUE"))) is PycurlTransport


class FakeOsModule:

    def __init__(self, env_val):
        self.env_val = env_val

    def getenv(self, key, default):
        return self.env_val


@skip_unless_module("pycurl")
def test_curl_post_file_converts_connection_error():
    """A connection-level pycurl failure in post_file must surface as a
    structured PulsarClientTransportError, not a raw pycurl.error. Callers
    classify transport failures by that type; a bare pycurl.error is invisible
    to them."""
    import pycurl

    curl = mock.Mock()
    curl.perform.side_effect = pycurl.error(pycurl.E_COULDNT_CONNECT, "Couldn't connect to server")
    with NamedTemporaryFile() as f:
        with mock.patch.object(curl_transport, "_new_curl_object", return_value=curl):
            with pytest.raises(PulsarClientTransportError) as exc_info:
                curl_transport.post_file("http://galaxy.test/api/jobs/1/files", f.name)
    assert exc_info.value.code == PulsarClientTransportError.CONNECTION_REFUSED
    assert exc_info.value.transport_code == pycurl.E_COULDNT_CONNECT


@skip_unless_module("pycurl")
def test_curl_get_file_converts_connection_error(tmp_path):
    """Same conversion on the download half of staging."""
    import pycurl

    curl = mock.Mock()
    curl.perform.side_effect = pycurl.error(pycurl.E_OPERATION_TIMEDOUT, "Operation timed out")
    with mock.patch.object(curl_transport, "_new_curl_object", return_value=curl):
        with mock.patch.object(curl_transport, "get_size", return_value=-1):
            with pytest.raises(PulsarClientTransportError) as exc_info:
                curl_transport.get_file("http://galaxy.test/files/out.dat", str(tmp_path / "out.dat"))
    assert exc_info.value.code == PulsarClientTransportError.TIMEOUT


def test_post_file_missing_file_raises_file_not_found():
    """A missing local file is FileNotFoundError, matching the requests transport
    and the builtin. Staging policy keys on FileNotFoundError to decide what
    stays recoverable, so a bare Exception here is not interchangeable."""
    with pytest.raises(FileNotFoundError):
        curl_transport.post_file("http://galaxy.test/api/jobs/1/files", "/does/not/exist")


class _RecordingPutApp:
    """Receives PUTs as an object store does, answering with an ETag."""

    def __init__(self, status="200 OK"):
        self.status = status
        self.requests = []

    def __call__(self, environ, start_response):
        length = environ.get("CONTENT_LENGTH")
        body = environ["wsgi.input"].read(int(length)) if length else b""
        self.requests.append({
            "method": environ["REQUEST_METHOD"],
            "content_length": length,
            "transfer_encoding": environ.get("HTTP_TRANSFER_ENCODING"),
            "custom": environ.get("HTTP_X_AMZ_META_TEST"),
            "body": body,
        })
        start_response(self.status, [("Content-Type", "text/plain"), ("Content-Length", "0"), ("ETag", '"abc123"')])
        return [b""]


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_sends_the_file_with_its_length_and_headers(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"0123456789")
    app = _RecordingPutApp()
    with server_for_test_app(TestApp(app)) as server:
        response_headers = put_file(server.application_url, str(source), headers={"x-amz-meta-test": "yes"})
    (request,) = app.requests
    assert request["method"] == "PUT"
    assert request["body"] == b"0123456789"
    assert request["content_length"] == "10"
    assert request["transfer_encoding"] is None
    assert request["custom"] == "yes"
    assert response_headers["etag"] == '"abc123"'


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_sends_a_byte_range(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"0123456789")
    app = _RecordingPutApp()
    with server_for_test_app(TestApp(app)) as server:
        put_file(server.application_url, str(source), offset=3, size=4)
    (request,) = app.requests
    assert request["body"] == b"3456"
    assert request["content_length"] == "4"


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_sends_an_empty_file(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"")
    app = _RecordingPutApp()
    with server_for_test_app(TestApp(app)) as server:
        put_file(server.application_url, str(source))
    (request,) = app.requests
    assert request["body"] == b""
    assert request["content_length"] == "0"


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_raises_with_the_status_of_a_refused_upload(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    app = _RecordingPutApp(status="403 Forbidden")
    with server_for_test_app(TestApp(app)) as server:
        with pytest.raises(Exception) as exc_info:
            put_file(server.application_url, str(source))
    assert http_status_code(exc_info.value) == 403


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_missing_file_raises_file_not_found(put_file):
    with pytest.raises(FileNotFoundError):
        put_file("http://galaxy.test/objects/1", "/does/not/exist")


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_times_out_when_the_server_stalls(tmp_path, put_file):
    """A server that accepts the upload and never answers must not block postprocessing forever."""
    source = tmp_path / "source"
    source.write_bytes(b"x")
    with silent_server() as url:
        with mock.patch.object(requests_transport, "PUT_STALL_TIMEOUT", 1):
            with pytest.raises(Exception) as exc_info:
                put_file(url, str(source))
    assert is_transient_http_error(exc_info.value)


class _RedirectingApp:
    """Redirects the first request to a page that answers 200, as a login proxy might."""

    def __init__(self, status):
        self.status = status
        self.requests = []

    def __call__(self, environ, start_response):
        length = environ.get("CONTENT_LENGTH")
        environ["wsgi.input"].read(int(length)) if length else b""
        self.requests.append((environ["REQUEST_METHOD"], environ["PATH_INFO"]))
        if environ["PATH_INFO"] == "/login":
            start_response("200 OK", [("Content-Length", "0")])
        else:
            start_response(self.status, [("Location", "/login"), ("Content-Length", "0")])
        return [b""]


@pytest.mark.parametrize("status", ["302 Found", "307 Temporary Redirect"])
@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_fails_on_a_redirect(tmp_path, put_file, status):
    # Following it would send no body (or hang), and a 2xx after it would pass for a finished upload.
    source = tmp_path / "source"
    source.write_bytes(b"0123456789")
    app = _RedirectingApp(status)
    with server_for_test_app(TestApp(app)) as server:
        with pytest.raises(Exception) as exc_info:
            put_file(f"{server.application_url}/upload", str(source))
    assert http_status_code(exc_info.value) == int(status.split()[0])
    assert app.requests == [("PUT", "/upload")]


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_refuses_a_non_http_url(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"0123456789")
    destination = tmp_path / "written_by_put_file"
    with pytest.raises(Exception):
        put_file(destination.as_uri(), str(source))
    assert not destination.exists()


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_sends_a_header_with_an_empty_value(tmp_path, put_file):
    # A signed upload fails if a header it signed, even an empty one, is missing.
    source = tmp_path / "source"
    source.write_bytes(b"x")
    app = _RecordingPutApp()
    with server_for_test_app(TestApp(app)) as server:
        put_file(server.application_url, str(source), headers={"x-amz-meta-test": ""})
    (request,) = app.requests
    assert request["custom"] == ""


@pytest.mark.parametrize(
    "app",
    [lambda: _RecordingPutApp(status="403 Forbidden"), lambda: _RedirectingApp("307 Temporary Redirect")],
    ids=["refused", "redirected"],
)
@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_error_names_the_url_but_not_its_query(tmp_path, put_file, app):
    # A presigned upload URL's query is its signature.
    source = tmp_path / "source"
    source.write_bytes(b"x")
    with server_for_test_app(TestApp(app())) as server:
        with pytest.raises(Exception) as raised:
            put_file(f"{server.application_url}/upload{CREDENTIALS_QUERY}", str(source))
    # Still classified by its status code.
    assert http_status_code(raised.value) in (403, 307)
    _assert_names_the_url_but_not_its_query(_shown(raised), f"{server.application_url}/upload")


@pytest.mark.parametrize("put_file", put_file_implementations())
def test_put_file_connection_error_leaves_out_the_urls_query(tmp_path, put_file):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    with pytest.raises(Exception) as raised:
        put_file(_url_nothing_listens_on() + CREDENTIALS_QUERY, str(source))
    # Still retried.
    assert is_transient_http_error(raised.value)
    for credential in CREDENTIALS:
        assert credential not in _shown(raised)
