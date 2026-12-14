"""Where the HTTP client puts job parameters and the private token.

With ``send_params_in_body`` the client sends the launch parameters in the request body and
the private token in a header. Clients without it, which send both in the query string, are
covered by the integration tests.
"""
import json
from urllib.parse import unquote_plus

import pytest
from webtest import TestApp

from pulsar.client.manager import ClientManager
from pulsar.client.transport.curl import curl_available
from .test_utils import (
    server_for_test_app,
    test_pulsar_app,
    wait_for,
)

PRIVATE_TOKEN = "testtoken-3f9a1c"
TOKEN_HEADER = {"X-Pulsar-Private-Token": PRIVATE_TOKEN}
ENV_VALUE = "env-välue-7d2e4b"


class RecordingMiddleware:
    """Records the path and query string of each request the Pulsar web app receives."""

    def __init__(self, app):
        self.app = app
        self.urls = []

    def __call__(self, environ, start_response):
        self.urls.append(unquote_plus(environ.get("PATH_INFO", "") + "?" + environ.get("QUERY_STRING", "")))
        return self.app(environ, start_response)


@pytest.fixture
def app():
    with test_pulsar_app(app_conf={"private_token": PRIVATE_TOKEN}) as app:
        yield app


@pytest.mark.parametrize(
    "transport", ["urllib", pytest.param("curl", marks=pytest.mark.skipif(not curl_available, reason="no pycurl"))]
)
def test_launch_params_in_body(app, transport):
    recorder = RecordingMiddleware(app.app)
    with server_for_test_app(TestApp(recorder)) as server:
        destination = {"url": server.application_url, "private_token": PRIVATE_TOKEN, "send_params_in_body": True}
        client = ClientManager(transport=transport).get_client(destination, "42")
        outputs_directory = client.setup()["outputs_directory"]
        uploaded = client.put_file(__file__, "tool", name="script.py", contents="print(1)")["path"]
        command_line = "python -c \"import os; open('%s/env_out', 'w').write(os.environ['TEST_LAUNCH_ENV'])\"" % outputs_directory
        client.launch(command_line, env=[{"name": "TEST_LAUNCH_ENV", "value": ENV_VALUE}])
        status = wait_for(client.full_status, "job to complete", until=lambda s: s["complete"] == "true", timeout=30, interval=.1)
        assert status["returncode"] == 0, status
        with open(uploaded) as f:
            assert f.read() == "print(1)"
        with open("%s/env_out" % outputs_directory) as f:
            assert f.read() == ENV_VALUE
        client.kill()
        client.clean()

    # The upload's body is the file, so its parameters stay in the query.
    assert any(url.startswith("/jobs/42/files?") and "name=script.py" in url for url in recorder.urls)
    assert any(url.startswith("/jobs/42/submit") for url in recorder.urls)
    for url in recorder.urls:
        assert PRIVATE_TOKEN not in url
        assert "TEST_LAUNCH_ENV" not in url


def test_wrong_or_missing_token_rejected(app):
    app.post("/jobs", {"job_id": "1"}, status=401)
    app.post("/jobs", {"job_id": "1"}, headers={"X-Pulsar-Private-Token": "wrong"}, status=401)
    app.post("/jobs?job_id=1&private_token=wrong", status=401)


@pytest.mark.parametrize("url, form", [
    ("/jobs", {"job_id": "3", "manager": "not-a-manager"}),
    ("/jobs?job_id=3&manager=not-a-manager", {}),
])
def test_request_cannot_replace_app_arguments(app, url, form):
    setup = json.loads(app.post(url, form, headers=TOKEN_HEADER).body)
    assert setup["job_id"] == "3"
    app.delete("/jobs/3", headers=TOKEN_HEADER)
