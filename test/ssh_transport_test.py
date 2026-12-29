import shlex
from unittest import mock

import pytest

from pulsar.client.transport import (
    rsync_get_file,
    rsync_post_file,
    scp_post_file,
)

REMOTE_DIRECTORY = "/galaxy/files/a b; touch $(id)"
REMOTE_PATH = f"{REMOTE_DIRECTORY}/it's.dat"
CONNECTION = ("user", "galaxy.test", 22, "/tmp/key")


@pytest.fixture
def commands():
    with mock.patch("pulsar.client.transport.ssh.subprocess.check_call", return_value=0) as check_call:
        yield lambda: [call.args[0] for call in check_call.call_args_list]


def test_rsync_get_file_hides_remote_path_from_remote_shell(commands):
    rsync_get_file(REMOTE_PATH, "/staging/input.dat", *CONNECTION)
    (rsync,) = commands()
    assert "-s" in rsync
    assert rsync[-2:] == [f"user@galaxy.test:{REMOTE_PATH}", "/staging/input.dat"]


def test_rsync_post_file_hides_remote_path_from_remote_shell(commands):
    rsync_post_file("/staging/output.dat", REMOTE_PATH, *CONNECTION)
    _, rsync = commands()
    assert "-s" in rsync
    assert rsync[-2:] == ["/staging/output.dat", f"user@galaxy.test:{REMOTE_PATH}"]


@pytest.mark.parametrize("post_file", [rsync_post_file, scp_post_file])
def test_remote_directory_is_quoted_for_remote_shell(commands, post_file):
    post_file("/staging/output.dat", REMOTE_PATH, *CONNECTION)
    mkdir = commands()[0]
    remote_command = " ".join(mkdir[mkdir.index("user@galaxy.test") + 1:])
    assert shlex.split(remote_command) == ["mkdir", "-p", REMOTE_DIRECTORY]
