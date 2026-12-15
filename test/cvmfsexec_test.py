"""Unit tests for the cvmfsexec job-script helper (pulsar.managers.util.cvmfsexec)."""
import pytest

from pulsar.managers.util import cvmfsexec

RETURN_CODE_PATH = "/jobs/7/return_code"


def _guarded(command, message):
    return f"{command} || {{ echo 'cvmfsexec: {message}' >&2; echo 1 > {RETURN_CODE_PATH}; exit 1; }}"


def test_parse_none_disabled():
    assert cvmfsexec.parse(None) is None
    assert cvmfsexec.parse({}) is None


def test_parse_defaults():
    config = cvmfsexec.parse({
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
    })
    assert config.mode == cvmfsexec.MODE_MOUNTREPO
    assert config.path == "/opt/cvmfsexec"
    assert config.repositories == ["data.galaxyproject.org", "singularity.galaxyproject.org"]


def test_parse_requires_path():
    with pytest.raises(ValueError):
        cvmfsexec.parse({"repositories": ["a"]})


def test_parse_requires_repositories():
    with pytest.raises(ValueError):
        cvmfsexec.parse({"path": "/opt/cvmfsexec"})


def test_parse_rejects_invalid_mode():
    with pytest.raises(ValueError):
        cvmfsexec.parse({"mode": "bogus", "path": "/x", "repositories": ["a"]})


def test_setup_commands_mountrepo():
    config = cvmfsexec.parse({
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
    })
    commands = cvmfsexec.setup_commands(config, "/jobs/7", RETURN_CODE_PATH)
    # Absolute job directory used directly (no $CVMFSEXEC_DIR shell variable).
    assert commands[0].startswith("cp /opt/cvmfsexec /jobs/7/cvmfsexec ")
    assert any(c.startswith("/jobs/7/cvmfsexec -v >/dev/null ") for c in commands)
    assert any(c.startswith("[ -d /jobs/7/.cvmfsexec ] ") for c in commands)
    # Unmount cleanup is an EXIT handler (exit_handler_commands), not part of the
    # setup preamble, and nothing here claims the trap slot directly.
    assert not any("umountrepo" in c for c in commands)
    assert not any(c.startswith("trap ") for c in commands)
    # Each mount aborts the job with a diagnostic on failure (point 4).
    assert _guarded(
        "/jobs/7/.cvmfsexec/mountrepo data.galaxyproject.org", "failed to mount data.galaxyproject.org"
    ) in commands
    assert any(c.startswith("/jobs/7/.cvmfsexec/mountrepo singularity.galaxyproject.org ") for c in commands)
    assert not any("CVMFSEXEC_DIR" in c for c in commands)


def test_add_exit_handlers_mountrepo_unmounts():
    from pulsar.managers.util.job_script import ExitHandlers
    handlers = ExitHandlers()
    config = cvmfsexec.parse({
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
    })
    cvmfsexec.add_exit_handlers(handlers, config, "/jobs/7")
    # cvmfsexec only contributes to the generic ExitHandlers collector.
    assert handlers.commands == ["/jobs/7/.cvmfsexec/umountrepo -a"]


def test_add_exit_handlers_namespace_is_noop():
    from pulsar.managers.util.job_script import ExitHandlers
    handlers = ExitHandlers()
    config = cvmfsexec.parse({
        "mode": "namespace",
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org"],
    })
    cvmfsexec.add_exit_handlers(handlers, config, "/jobs/7")
    assert handlers.commands == []


def test_setup_commands_quotes_shell_metacharacters():
    # A per-job override arrives over the wire; a repository (or path) carrying
    # shell metacharacters must be quoted, never interpolated raw.
    config = cvmfsexec.parse({
        "path": "/opt/cvmfsexec",
        "repositories": ["$(touch pwned)"],
    })
    commands = cvmfsexec.setup_commands(config, "/jobs/7", RETURN_CODE_PATH)
    mount = next(c for c in commands if c.startswith("/jobs/7/.cvmfsexec/mountrepo "))
    assert mount.startswith("/jobs/7/.cvmfsexec/mountrepo '$(touch pwned)'")


def test_setup_commands_namespace_installs_launcher_and_exports_env():
    config = cvmfsexec.parse({
        "mode": "namespace",
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org"],
    })
    # Namespace mode runs the job's own launcher copy, like mountrepo mode, then
    # exports the shell state (tmp dirs, Galaxy env, and the setup function) that
    # would otherwise not cross the `bash -c` boundary of the wrap.
    assert cvmfsexec.setup_commands(config, "/jobs/7", RETURN_CODE_PATH) == [
        _guarded("cp /opt/cvmfsexec /jobs/7/cvmfsexec", "failed to install launcher"),
        _guarded("/jobs/7/cvmfsexec -v >/dev/null", "failed to bootstrap dist tree"),
        _guarded("[ -d /jobs/7/.cvmfsexec ]", "path is not a self-extracting distribution (makedist -o)"),
        "export TMP TEMP TMPDIR",
        "export GALAXY_VIRTUAL_ENV _GALAXY_VIRTUAL_ENV GALAXY_LIB GALAXY_PYTHON",
        "export -f _galaxy_setup_environment",
    ]


def test_wrap_command_namespace_uses_job_launcher():
    config = cvmfsexec.parse({
        "mode": "namespace",
        "path": "/opt/cvmfsexec",
        "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
    })
    wrapped = cvmfsexec.wrap_command(config, "run_tool --flag", "/jobs/7")
    assert wrapped == (
        "/jobs/7/cvmfsexec data.galaxyproject.org singularity.galaxyproject.org "
        "-- /bin/bash -c 'run_tool --flag'"
    )


def test_wrap_command_mountrepo_is_noop():
    config = cvmfsexec.parse({
        "path": "/opt/cvmfsexec",
        "repositories": ["singularity.galaxyproject.org"],
    })
    assert cvmfsexec.wrap_command(config, "run_tool", "/jobs/7") == "run_tool"


LAUNCHER_DIR_CONFIG = {
    "mode": "namespace",
    "path": "/opt/cvmfsexec",
    "repositories": ["data.galaxyproject.org"],
    "launcher_dir": "$TMPDIR",
}


def test_parse_launcher_dir_requires_namespace_mode():
    with pytest.raises(ValueError):
        cvmfsexec.parse(dict(LAUNCHER_DIR_CONFIG, mode="mountrepo"))


@pytest.mark.parametrize(
    "launcher_dir", ["relative/dir", "$(touch pwned)", "/tmp/a b", '/tmp/"x"', "$TMPDIR;rm", "/tmp/x\n", 5, ["/tmp"]]
)
def test_parse_launcher_dir_rejects_unsafe_values(launcher_dir):
    with pytest.raises(ValueError):
        cvmfsexec.parse(dict(LAUNCHER_DIR_CONFIG, launcher_dir=launcher_dir))


@pytest.mark.parametrize("launcher_dir", ["$TMPDIR", "${TMPDIR}/pulsar", "/local/scratch"])
def test_parse_launcher_dir_accepts_paths_and_variables(launcher_dir):
    assert cvmfsexec.parse(dict(LAUNCHER_DIR_CONFIG, launcher_dir=launcher_dir)).launcher_dir == launcher_dir


def test_setup_commands_namespace_launcher_dir():
    config = cvmfsexec.parse(LAUNCHER_DIR_CONFIG)
    assert cvmfsexec.setup_commands(config, "/jobs/7", RETURN_CODE_PATH) == [
        _guarded(
            '_PULSAR_CVMFSEXEC_DIR=$(mktemp -d "$TMPDIR"/cvmfsexec-XXXXXX)',
            "failed to create a directory in launcher_dir",
        ),
        'echo "cvmfsexec: launcher in $_PULSAR_CVMFSEXEC_DIR" >&2',
        _guarded('cp /opt/cvmfsexec "$_PULSAR_CVMFSEXEC_DIR"/cvmfsexec', "failed to install launcher"),
        _guarded('"$_PULSAR_CVMFSEXEC_DIR"/cvmfsexec -v >/dev/null', "failed to bootstrap dist tree"),
        _guarded(
            '[ -d "$_PULSAR_CVMFSEXEC_DIR"/.cvmfsexec ]', "path is not a self-extracting distribution (makedist -o)"
        ),
        "export TMP TEMP TMPDIR",
        "export GALAXY_VIRTUAL_ENV _GALAXY_VIRTUAL_ENV GALAXY_LIB GALAXY_PYTHON",
        "export -f _galaxy_setup_environment",
    ]


def test_wrap_command_namespace_launcher_dir():
    config = cvmfsexec.parse(LAUNCHER_DIR_CONFIG)
    assert cvmfsexec.wrap_command(config, "run_tool", "/jobs/7") == (
        "\"$_PULSAR_CVMFSEXEC_DIR\"/cvmfsexec data.galaxyproject.org -- /bin/bash -c run_tool"
    )


def test_add_exit_handlers_namespace_launcher_dir_removes_copy():
    from pulsar.managers.util.job_script import ExitHandlers
    handlers = ExitHandlers()
    cvmfsexec.add_exit_handlers(handlers, cvmfsexec.parse(LAUNCHER_DIR_CONFIG), "/jobs/7")
    assert handlers.commands == [
        'if [ -n "${_PULSAR_CVMFSEXEC_DIR:-}" ]; then rm -rf "$_PULSAR_CVMFSEXEC_DIR"; fi'
    ]
