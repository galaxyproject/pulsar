"""Classify exceptions raised by Pulsar transports as transient or permanent.

Used as the ``should_retry`` predicate for ``RetryActionExecutor`` so that
staging actions retry on transient HTTP failures (5xx, 429, connection
errors) but fail fast on permanent ones (4xx client errors).
"""
import socket
import subprocess
from urllib.error import (
    HTTPError as UrllibHTTPError,
    URLError,
)

import requests

from ..exceptions import PulsarClientTransportError

# Per RFC 6585 / RFC 9110 plus de-facto convention used by urllib3,
# Google Cloud SDK, AWS SDK, Azure SDK:
#   408 Request Timeout    — server gave up waiting
#   425 Too Early          — replay-protection backoff
#   429 Too Many Requests  — rate limited (honor Retry-After)
#   500 Internal Server Error
#   502 Bad Gateway        — the nginx-upstream case from #443
#   503 Service Unavailable
#   504 Gateway Timeout
TRANSIENT_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def http_status_code(exc):
    """Best-effort HTTP status code from a transport exception, else ``None``.

    Normalizes the several exception shapes Pulsar transports raise (requests
    ``HTTPError``, urllib ``HTTPError``, ``PulsarClientTransportError``) into a
    single integer status, so callers can react to specific codes (e.g. a 403
    that means the Galaxy server authoritatively refused an upload).
    """
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code
    if isinstance(exc, UrllibHTTPError):
        return exc.code
    if isinstance(exc, PulsarClientTransportError) and exc.code == PulsarClientTransportError.NOT_200:
        try:
            return int(exc.transport_code)
        except (TypeError, ValueError):
            return None
    return None


def is_transport_error(exc):
    """Return True if ``exc`` reports a transport failure rather than a tool one.

    ``PulsarClientTransportError`` is raised by the curl and urllib transports
    and deliberately subclasses plain ``Exception``, so an ``isinstance(exc,
    OSError)`` test — which correctly catches the requests transport, whose
    ``HTTPError`` is an ``OSError`` — silently misses it. Callers deciding
    whether a failure may be downgraded need both.
    """
    return isinstance(exc, PulsarClientTransportError)


def _status_is_transient(status):
    try:
        return int(status) in TRANSIENT_HTTP_STATUS
    except (TypeError, ValueError):
        return True


def is_transient_http_error(exc):
    """Return True if ``exc`` should be retried.

    The default for unrecognized exceptions is True so that non-HTTP failures
    (filesystem hiccups, SSH disconnects, etc.) keep retrying as they did
    before this predicate existed. We only opt *out* of retry for things we
    positively recognize as permanent client errors.
    """
    # Connection-level failures: always transient.
    if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True

    # HTTP responses with a status code we can read.
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return _status_is_transient(exc.response.status_code)
    if isinstance(exc, UrllibHTTPError):
        return _status_is_transient(exc.code)
    if isinstance(exc, PulsarClientTransportError):
        # transport_code is an HTTP status only for NOT_200. Everything else is a
        # connection-level failure (the curl transport puts the pycurl error
        # number there) and is always transient.
        if exc.code == PulsarClientTransportError.NOT_200:
            return _status_is_transient(exc.transport_code)
        return True

    # urllib.error.URLError without an HTTP status is connection-level.
    if isinstance(exc, URLError):
        return True

    # Unknown — be conservative and retry. Preserves prior behavior for
    # filesystem, SSH, and other non-HTTP exceptions that staging actions
    # can raise.
    return True


# Statuses a proxy or load balancer answers with when the server behind it is down.
UNREACHABLE_HTTP_STATUS = frozenset({502, 503, 504})

# The curl errors that mean the connection to the host failed. Every other one is about
# the transfer itself, such as 23, a download that cannot be written to a full disk, or
# 1, a URL scheme that is not allowed. Spelled as numbers, as pycurl is optional.
UNREACHABLE_CURL_ERRORS = frozenset({
    5,   # E_COULDNT_RESOLVE_PROXY
    6,   # E_COULDNT_RESOLVE_HOST
    7,   # E_COULDNT_CONNECT
    28,  # E_OPERATION_TIMEDOUT
    35,  # E_SSL_CONNECT_ERROR
    52,  # E_GOT_NOTHING
    55,  # E_SEND_ERROR
    56,  # E_RECV_ERROR
})


def is_host_unreachable(exc):
    """Return True if ``exc`` shows the host a transfer talks to is down or unreachable.

    Narrower than :func:`is_transient_http_error`: a filesystem error, a 500 for
    one bad dataset or a rate limit says nothing about whether the host is up.
    """
    if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    status = http_status_code(exc)
    if status is not None:
        return status in UNREACHABLE_HTTP_STATUS
    if isinstance(exc, PulsarClientTransportError):
        if exc.code == PulsarClientTransportError.UNKNOWN and exc.transport_code is not None:
            return exc.transport_code in UNREACHABLE_CURL_ERRORS
        # The other codes, and urllib's errors, which have no transport code, are connection-level.
        return exc.code != PulsarClientTransportError.NOT_200
    if isinstance(exc, subprocess.CalledProcessError):
        # ssh, and rsync and scp over it, exit with 255 when they cannot connect.
        return exc.returncode == 255
    # urllib.error.URLError without an HTTP status is connection-level.
    return isinstance(exc, URLError)
