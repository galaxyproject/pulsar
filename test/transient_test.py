"""Unit tests for ``pulsar.client.transport.transient.is_transient_http_error``.

Pure unit tests with synthetic exceptions — no network, no fixtures. The
integration test that proves the predicate fires correctly through
``RetryActionExecutor`` lives in ``client_transport_test.py``.
"""
import socket
import subprocess
from urllib.error import (
    HTTPError as UrllibHTTPError,
    URLError,
)

import requests

from pulsar.client.exceptions import PulsarClientTransportError
from pulsar.client.transport.transient import (
    http_status_code,
    is_host_unreachable,
    is_transient_http_error,
    TRANSIENT_HTTP_STATUS,
)


def _requests_http_error(status_code):
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(response=response)


def _urllib_http_error(code):
    return UrllibHTTPError(url="http://example/", code=code, msg="err", hdrs=None, fp=None)


def test_transient_status_set():
    # Lock the policy so changing it requires a deliberate test edit.
    assert frozenset({408, 425, 429, 500, 502, 503, 504}) == TRANSIENT_HTTP_STATUS


def test_requests_5xx_is_transient():
    for code in (500, 502, 503, 504):
        assert is_transient_http_error(_requests_http_error(code)), code


def test_requests_429_is_transient():
    assert is_transient_http_error(_requests_http_error(429))


def test_requests_4xx_is_permanent():
    for code in (400, 401, 403, 404, 405, 409, 410, 413, 415, 422):
        assert not is_transient_http_error(_requests_http_error(code)), code


def test_requests_connection_and_timeout_are_transient():
    assert is_transient_http_error(requests.ConnectionError())
    assert is_transient_http_error(requests.Timeout())


def test_urllib_status_classified():
    assert is_transient_http_error(_urllib_http_error(502))
    assert is_transient_http_error(_urllib_http_error(429))
    assert not is_transient_http_error(_urllib_http_error(404))
    assert not is_transient_http_error(_urllib_http_error(403))


def test_urllib_urlerror_no_status_is_transient():
    """URLError without an HTTP status is a connection-level failure."""
    assert is_transient_http_error(URLError("connection refused"))


def _not_200(status):
    return PulsarClientTransportError(code=PulsarClientTransportError.NOT_200, transport_code=status)


def _curl_error(code):
    return PulsarClientTransportError(transport_code=code, transport_message="curl failed")


def test_pulsar_client_transport_error_status_classified():
    assert is_transient_http_error(_not_200(502))
    assert is_transient_http_error(_not_200(429))
    assert not is_transient_http_error(_not_200(404))


def test_pulsar_client_transport_error_curl_codes_are_transient():
    """The curl transport reports connection-level failures with the pycurl
    error number as transport_code. Those are not HTTP statuses and a few of
    them (7, 18, 28, 35, 56, 92) look like permanent client errors if read as
    one; all are retried."""
    for code in (7, 18, 28, 35, 56, 92):
        assert is_transient_http_error(_curl_error(code)), code
    assert is_transient_http_error(
        PulsarClientTransportError(code=PulsarClientTransportError.TIMEOUT, transport_code=28)
    )


def test_pulsar_client_transport_error_string_codes_are_transient():
    """Non-numeric transport_code values (TIMEOUT, CONNECTION_REFUSED) come
    from connection-level failures and should be retried."""
    assert is_transient_http_error(
        PulsarClientTransportError(code=PulsarClientTransportError.TIMEOUT)
    )
    assert is_transient_http_error(
        PulsarClientTransportError(code=PulsarClientTransportError.CONNECTION_REFUSED)
    )


def test_socket_and_builtin_connection_errors_are_transient():
    assert is_transient_http_error(socket.timeout())
    assert is_transient_http_error(TimeoutError())
    assert is_transient_http_error(ConnectionError())


def test_http_status_code_extracts_across_exception_shapes():
    assert http_status_code(_requests_http_error(403)) == 403
    assert http_status_code(_urllib_http_error(403)) == 403
    assert http_status_code(_not_200(403)) == 403


def test_http_status_code_none_when_unavailable():
    # Connection-level / non-numeric transport codes have no HTTP status.
    assert http_status_code(ConnectionError()) is None
    assert http_status_code(PulsarClientTransportError(code=PulsarClientTransportError.TIMEOUT)) is None
    assert http_status_code(_curl_error(92)) is None
    assert http_status_code(requests.HTTPError()) is None


def test_unknown_exception_defaults_to_transient():
    """Non-HTTP exceptions (filesystem, SSH, etc.) preserve the prior
    retry-everything behavior so this change is additive, not regressive."""
    class SomeOtherError(Exception):
        pass

    assert is_transient_http_error(SomeOtherError())
    assert is_transient_http_error(OSError("disk hiccup"))


def test_connection_failures_show_the_host_is_unreachable():
    for exc in (
        ConnectionError(),
        socket.timeout(),
        requests.ConnectionError(),
        requests.Timeout(),
        URLError("refused"),
        PulsarClientTransportError(code=PulsarClientTransportError.CONNECTION_REFUSED),
        PulsarClientTransportError(code=PulsarClientTransportError.TIMEOUT, transport_code=28),
        PulsarClientTransportError(transport_code=6),
        PulsarClientTransportError(transport_code=56),
        # urllib's, which has no code.
        PulsarClientTransportError(transport_message="Name or service not known"),
        subprocess.CalledProcessError(255, ["rsync"]),
    ):
        assert is_host_unreachable(exc), exc


def test_a_down_upstream_shows_the_host_is_unreachable():
    for code in (502, 503, 504):
        assert is_host_unreachable(_requests_http_error(code)), code
        assert is_host_unreachable(_urllib_http_error(code)), code
        assert is_host_unreachable(
            PulsarClientTransportError(code=PulsarClientTransportError.NOT_200, transport_code=code)
        ), code


def test_failures_of_a_reachable_host_or_of_the_job_do_not():
    for exc in (
        _requests_http_error(500),
        _requests_http_error(429),
        _urllib_http_error(404),
        PulsarClientTransportError(code=PulsarClientTransportError.NOT_200, transport_code=500),
        PermissionError("denied"),
        OSError(28, "No space left on device"),
        # curl: a scheme that is not allowed, a full disk, an unreadable file, too many redirects.
        *(PulsarClientTransportError(transport_code=code) for code in (1, 23, 26, 47)),
        subprocess.CalledProcessError(23, ["rsync"]),
    ):
        assert not is_host_unreachable(exc), exc
