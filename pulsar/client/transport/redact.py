"""Keep the queries of staging URLs out of logs and error messages.

Galaxy puts credentials in the query of each URL it gives Pulsar: its job key, the signature of
a staging URL or that of a presigned URL. A resubmitted job's URLs still work, so a log line or
an error message holding one would let its reader fetch the job's files.
"""
from contextlib import contextmanager
from typing import (
    Iterator,
    List,
    Set,
)

import requests


def without_query(url: str) -> str:
    """``url`` as logs and error messages show it: without its query (or fragment)."""
    return url.split("?", 1)[0].split("#", 1)[0]


@contextmanager
def requests_errors_without_queries(*urls: str) -> Iterator[None]:
    """Leave the queries of ``urls`` out of the message of any ``requests`` error raised inside.

    requests names the URL in its errors: ``for url: <url>`` in an ``HTTPError``, ``Max retries
    exceeded with url: <path and query>`` in a ``ConnectionError``. The error after a redirect
    names the URL redirected to (a presigned one, say), so the queries of the error's own
    request and response are left out too. The error keeps its type, request and response, which
    retry classification reads; the urllib3 error it was raised from, which names the URL too,
    is no longer shown with it.
    """
    try:
        yield
    except requests.RequestException as e:
        message = str(e)
        # Longest first: a query that starts another one would otherwise leave that one's tail.
        for query in sorted(_queries(*urls, *_urls_of(e)), key=len, reverse=True):
            message = message.replace(f"?{query}", "")
        e.args = (message,)
        raise e from None


def _urls_of(e: requests.RequestException) -> List[str]:
    return [r.url for r in (e.request, e.response) if r is not None and r.url]


def _queries(*urls: str) -> Set[str]:
    # Without the fragment, which requests does not send, so its errors never show it.
    return {query for query in (url.partition("?")[2].partition("#")[0] for url in urls) if query}
