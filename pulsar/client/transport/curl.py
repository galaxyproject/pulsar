import io
import logging
import os.path
from contextlib import contextmanager
from typing import Dict

import requests

try:
    import pycurl
    from pycurl import (
        Curl,
        error,
        HTTP_CODE,
    )
    curl_available = True
except ImportError:
    curl_available = False

from . import requests as requests_transport
from .redact import (
    requests_errors_without_queries,
    without_query,
)
from ..exceptions import PulsarClientTransportError

PYCURL_UNAVAILABLE_MESSAGE = \
    "You are attempting to use the Pycurl version of the Pulsar client but pycurl is unavailable."

NO_SUCH_FILE_MESSAGE = "Attempt to post file %s to URL %s, but file does not exist."
POST_FAILED_MESSAGE = "Failed to post_file properly for url %s, remote server returned status code of %s."
GET_FAILED_MESSAGE = "Failed to get_file properly for url %s, remote server returned status code of %s."
PUT_FAILED_MESSAGE = "Failed to put_file properly for url %s, remote server returned status code of %s."
# Bounded explicitly: libcurl before 8.3 follows redirect loops forever by default.
MAX_REDIRECTS = 5
# Seconds to wait to connect, and between bytes of the response, when sizing a
# partial download. Without it a server or proxy that accepts the connection but
# never answers blocks the staging action, and the retry that would resume the
# download never gets to run.
GET_SIZE_TIMEOUT = 60

log = logging.getLogger(__name__)


class PycurlTransport:

    def __init__(self, timeout=None, **kwrgs):
        self.timeout = timeout

    def execute(self, url, method=None, data=None, input_path=None, output_path=None, headers=None):
        buf = _open_output(output_path)
        input_fh = None
        try:
            with _curl_object_for_url(url) as c:
                c.setopt(c.WRITEFUNCTION, buf.write)
                if method:
                    c.setopt(c.CUSTOMREQUEST, method)
                if headers:
                    c.setopt(c.HTTPHEADER, [_header_line(name, value) for name, value in headers.items()])
                if input_path:
                    input_fh = open(input_path, "rb")
                    c.setopt(c.UPLOAD, 1)
                    c.setopt(c.READFUNCTION, input_fh.read)
                    filesize = os.path.getsize(input_path)
                    c.setopt(c.INFILESIZE, filesize)
                if data:
                    c.setopt(c.POST, 1)
                    if isinstance(data, str):
                        data = data.encode('UTF-8')
                    c.setopt(c.POSTFIELDS, data)
                if self.timeout:
                    c.setopt(c.TIMEOUT, self.timeout)
                _perform(c)
                if not output_path:
                    return buf.getvalue()
        finally:
            buf.close()
            if input_fh:
                input_fh.close()


def post_file(url, path):
    if not os.path.exists(path):
        # pycurl doesn't always produce a great exception for this,
        # wrap it in a better one.
        message = NO_SUCH_FILE_MESSAGE % (path, without_query(url))
        raise FileNotFoundError(message)
    with _curl_object_for_url(url) as c:
        c.setopt(c.HTTPPOST, [("file", (c.FORM_FILE, path.encode('ascii')))])
        _perform(c)
        status_code = int(c.getinfo(HTTP_CODE))
        if status_code != 200:
            raise PulsarClientTransportError(
                code=PulsarClientTransportError.NOT_200,
                transport_code=status_code,
                transport_message=POST_FAILED_MESSAGE % (without_query(url), status_code),
            )


def put_file(url, path, offset=0, size=None, headers=None) -> Dict[str, str]:
    """PUT ``size`` bytes of ``path`` from ``offset`` (by default the rest of the file) to ``url``.

    Sends an exact Content-Length, as presigned object store uploads require, and
    returns the response headers (lower-cased names), e.g. a part's ETag.
    """
    if size is None:
        size = os.path.getsize(path) - offset
    response_headers: Dict[str, str] = {}

    def record_header(line: bytes) -> None:
        name, separator, value = line.decode("iso-8859-1").partition(":")
        if separator:
            response_headers[name.strip().lower()] = value.strip()

    with open(path, "rb") as source, _curl_object_for_url(url) as c:
        source.seek(offset)
        # Targets come from Galaxy's answer: never let one write to file:// or another scheme.
        c.setopt(c.PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)
        c.setopt(c.UPLOAD, 1)
        c.setopt(c.READFUNCTION, requests_transport.FileRange(source, size).read)
        c.setopt(c.INFILESIZE_LARGE, size)
        # No "Expect: 100-continue": not every server or proxy in front of Galaxy answers it.
        c.setopt(c.HTTPHEADER, [_header_line(name, value) for name, value in (headers or {}).items()] + ["Expect:"])
        c.setopt(c.HEADERFUNCTION, record_header)
        c.setopt(c.WRITEFUNCTION, lambda data: None)
        c.setopt(c.CONNECTTIMEOUT, requests_transport.PUT_CONNECT_TIMEOUT)
        # Abort a transfer that moves no bytes in either direction for this long.
        c.setopt(c.LOW_SPEED_LIMIT, 1)
        c.setopt(c.LOW_SPEED_TIME, requests_transport.PUT_STALL_TIMEOUT)
        _perform(c)
        status_code = int(c.getinfo(HTTP_CODE))
        if not 200 <= status_code < 300:
            raise PulsarClientTransportError(
                code=PulsarClientTransportError.NOT_200,
                transport_code=status_code,
                transport_message=PUT_FAILED_MESSAGE % (without_query(url), status_code),
            )
    return response_headers


def _header_line(name: str, value: str) -> str:
    # libcurl drops a header written "Name:"; "Name;" sends it with an empty value.
    return f"{name}: {value}" if value else f"{name};"


def get_size(url) -> int:
    with requests_errors_without_queries(url), requests.head(
        url, headers={"accept-encoding": "identity"}, allow_redirects=True, timeout=GET_SIZE_TIMEOUT
    ) as response:
        if response.status_code >= 299:
            log.warning(
                "Response to HEAD request for '%s' with status code %s, cannot resume download",
                without_query(url),
                response.status_code,
            )
            return -1
        try:
            return int(response.headers["content-length"])
        except KeyError:
            log.error("'content-length' header not sent for '%s', cannot resume download", without_query(url))
            return -1


def get_file(url, path: str):
    resume_from = 0
    if os.path.exists(path):
        size = os.path.getsize(path)
        remote_size = get_size(url)
        if size and remote_size == size:
            # Already got the whole file, fixes https://github.com/galaxyproject/pulsar/issues/340
            return
        if size < remote_size:
            # We got some data left to download. With an unknown remote size, or a partial
            # file larger than the remote one (it changed), we start over.
            resume_from = size
    try:
        _download(url, path, resume_from)
    except PulsarClientTransportError as exc:
        if not (resume_from and _resume_refused(exc)):
            raise
        # The partial file can never be completed from here.
        log.info("server for %s cannot resume this transfer, downloading it again", without_query(url))
        _download(url, path, 0)


def _resume_refused(exc: PulsarClientTransportError) -> bool:
    if exc.code == PulsarClientTransportError.NOT_200:
        # The requested range is past the end of the (changed) remote file.
        return exc.transport_code == 416
    # The server ignores Range requests.
    return exc.transport_code == pycurl.E_RANGE_ERROR


def _download(url, path: str, resume_from: int):
    success_codes = [200, 206] if resume_from else [200]
    buf = _open_output(path, 'ab' if resume_from else 'wb')
    try:
        with _curl_object_for_url(url) as c:
            body = _SuccessBodyWriter(buf, success_codes)
            c.setopt(c.HEADERFUNCTION, body.header)
            c.setopt(c.WRITEFUNCTION, body.write)
            # Galaxy may redirect staging requests (e.g. to a presigned object store URL).
            c.setopt(c.FOLLOWLOCATION, 1)
            c.setopt(c.MAXREDIRS, MAX_REDIRECTS)
            if resume_from:
                log.info('transfer of %s will resume at %s bytes', without_query(url), resume_from)
                c.setopt(c.RESUME_FROM, resume_from)
            _perform(c)
            status_code = int(c.getinfo(HTTP_CODE))
            if status_code not in success_codes:
                raise PulsarClientTransportError(
                    code=PulsarClientTransportError.NOT_200,
                    transport_code=status_code,
                    transport_message=GET_FAILED_MESSAGE % (without_query(url), status_code),
                )
    finally:
        buf.close()


class _SuccessBodyWriter:
    """Write a response body to ``buf`` only if its status is in ``success_codes``.

    An error response's body (e.g. a proxy's 502 page) stays out of the file,
    because a retry resumes the download after whatever the file holds. pycurl
    refuses ``getinfo`` while a transfer runs, so the status comes from the
    status line of each response (one per redirect).
    """

    def __init__(self, buf, success_codes):
        self.buf = buf
        self.success_codes = success_codes
        self.status = None

    def header(self, line: bytes):
        if line.startswith(b"HTTP/"):
            self.status = int(line.split()[1])

    def write(self, data: bytes):
        if self.status in self.success_codes:
            self.buf.write(data)


def _open_output(output_path, mode='wb'):
    return open(output_path, mode) if output_path else io.BytesIO()


@contextmanager
def _curl_object_for_url(url):
    c = _new_curl_object()
    try:
        c.setopt(c.URL, url.encode('ascii'))
        yield c
    finally:
        c.close()


def _new_curl_object():
    try:
        return Curl()
    except NameError:
        raise ImportError(PYCURL_UNAVAILABLE_MESSAGE)


def _perform(c):
    """Run a prepared transfer, converting pycurl's error into a structured one.

    Transport failures have to reach callers as PulsarClientTransportError —
    that is the type staging policy and retry classification key on, and a bare
    pycurl.error is invisible to both.
    """
    try:
        c.perform()
    except error as exc:
        raise PulsarClientTransportError(
            _error_curl_to_pulsar(exc.args[0]),
            transport_code=exc.args[0],
            transport_message=exc.args[1])


def _error_curl_to_pulsar(code):
    if code == pycurl.E_OPERATION_TIMEDOUT:
        return PulsarClientTransportError.TIMEOUT
    elif code == pycurl.E_COULDNT_CONNECT:
        return PulsarClientTransportError.CONNECTION_REFUSED
    return None


__all__ = [
    'PycurlTransport',
    'get_file',
    'post_file',
    'put_file',
]
