"""Generate job-script shell for running under `cvmfsexec`.

`cvmfsexec <https://github.com/cvmfs/cvmfsexec>`_ provides access to CVMFS
repositories without root. Pulsar supports two execution modes, selected via a
``cvmfsexec`` manager option (or a per-job override delivered in
``setup_params``):

``namespace``
    ``cvmfsexec`` mounts the requested repositories into a mount namespace so
    they are available at the real ``/cvmfs``. The job command is run under a
    per-job copy of the launcher (``<job_directory>/cvmfsexec``, or a fresh
    directory under ``launcher_dir`` when that is set), and no path
    rewriting is needed. Requires unprivileged user namespaces (or a suitable
    setuid/fusermount fallback) on the execution host.

``mountrepo``
    For hosts where the mount namespace cannot be created, ``mountrepo``
    bind-mounts each repository under
    ``<job_directory>/.cvmfsexec/dist/cvmfs/<repo>`` instead of the real
    ``/cvmfs``. Because Galaxy resolves Singularity containers against the real
    ``/cvmfs`` on the Galaxy host and bakes that path into the job command, the
    host-side container image path must be remapped to the ``dist`` location.
    That rewrite is *not* done here: it is an ordinary path rewrite handled by
    Galaxy via a destination ``file_actions``/``file_action_config`` ``rewrite``
    rule (source ``/cvmfs/<repo>``, destination
    ``__PULSAR_JOB_DIRECTORY__/.cvmfsexec/dist/cvmfs/<repo>``). The
    ``__PULSAR_JOB_DIRECTORY__`` token is substituted by the Pulsar server with
    the absolute job directory (it survives ``shlex.quote`` on the client, unlike
    a ``$VAR``). This module only owns the cvmfsexec runtime setup (mount
    preamble and, for namespace mode, wrapping the command).

In both modes the configured ``path`` must be the self-extracting
distribution (``makedist -o``): it is copied into the job directory (or, in
namespace mode, into ``launcher_dir``) and extracts its ``.cvmfsexec`` tree
there, so each job has its own mount root, sockets and, unless an alien cache
or ``CVMFS_CACHE_BASE`` is configured, cache.

This module only generates strings; it performs no I/O so it is trivially
unit-testable.
"""
import re
import shlex
from typing import (
    List,
    Optional,
)

from galaxy.util import listify

MODE_MOUNTREPO = "mountrepo"
MODE_NAMESPACE = "namespace"
VALID_MODES = (MODE_MOUNTREPO, MODE_NAMESPACE)
DEFAULT_MODE = MODE_MOUNTREPO
LAUNCHER_DIR_PATTERN = re.compile(r"(\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})?[A-Za-z0-9_./-]*")
LAUNCHER_DIR_VARIABLE = "_PULSAR_CVMFSEXEC_DIR"


class CvmfsExecConfig:

    def __init__(
        self,
        mode: str,
        path: str,
        repositories: List[str],
        launcher_dir: Optional[str] = None,
    ):
        self.mode = mode
        self.path = path
        self.repositories = repositories
        self.launcher_dir = launcher_dir


def parse(raw) -> Optional[CvmfsExecConfig]:
    """Build a :class:`CvmfsExecConfig` from a raw mapping (or ``None``).

    Returns ``None`` when cvmfsexec is not configured.

    >>> parse(None) is None
    True
    >>> c = parse({"path": "/opt/cvmfsexec", "repositories": ["singularity.galaxyproject.org", "data.galaxyproject.org"]})
    >>> c.mode
    'mountrepo'
    >>> c.repositories
    ['singularity.galaxyproject.org', 'data.galaxyproject.org']
    >>> parse({"repositories": ["a"]})
    Traceback (most recent call last):
    ...
    ValueError: cvmfsexec configuration requires a 'path'
    >>> parse({"mode": "bogus", "path": "/x", "repositories": ["a"]})
    Traceback (most recent call last):
    ...
    ValueError: Invalid cvmfsexec mode 'bogus', must be one of: mountrepo, namespace
    """
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("cvmfsexec configuration must be a mapping")

    mode = raw.get("mode") or DEFAULT_MODE
    if mode not in VALID_MODES:
        raise ValueError(
            "Invalid cvmfsexec mode '%s', must be one of: %s" % (mode, ", ".join(VALID_MODES))
        )

    path = raw.get("path")
    if not path:
        raise ValueError("cvmfsexec configuration requires a 'path'")

    repositories = listify(raw.get("repositories"))
    if not repositories:
        raise ValueError("cvmfsexec configuration requires at least one repository")

    launcher_dir = raw.get("launcher_dir")
    if launcher_dir is not None and not isinstance(launcher_dir, str):
        raise ValueError("cvmfsexec 'launcher_dir' must be a string")
    if launcher_dir:
        if mode != MODE_NAMESPACE:
            raise ValueError("cvmfsexec 'launcher_dir' is only supported in namespace mode")
        if not LAUNCHER_DIR_PATTERN.fullmatch(launcher_dir) or not launcher_dir.startswith(("/", "$")):
            raise ValueError(
                "cvmfsexec 'launcher_dir' must be an absolute path, optionally starting with an "
                "environment variable such as $TMPDIR"
            )

    return CvmfsExecConfig(
        mode=mode,
        path=path,
        repositories=repositories,
        launcher_dir=launcher_dir or None,
    )


# Shell state the job-script template sets but does not export, which the
# namespace-mode wrap (a fresh ``/bin/bash -c``) would otherwise lose. The
# ``TMP*`` vars are read by the ``singularity`` invocation (``SINGULARITYENV_*``
# pass-through); the ``GALAXY_*`` vars and the ``_galaxy_setup_environment``
# function are used by the in-job (remote) metadata segment. ``export -f`` is a
# bash builtin (the wrap uses ``/bin/bash``).
NAMESPACE_EXPORT_COMMANDS = [
    "export TMP TEMP TMPDIR",
    "export GALAXY_VIRTUAL_ENV _GALAXY_VIRTUAL_ENV GALAXY_LIB GALAXY_PYTHON",
    "export -f _galaxy_setup_environment",
]


def _launcher_home(config: CvmfsExecConfig, job_directory: str) -> str:
    if config.launcher_dir:
        return '"$%s"' % LAUNCHER_DIR_VARIABLE
    return shlex.quote(job_directory)


def _launcher(config: CvmfsExecConfig, job_directory: str) -> str:
    """The job's own copy of the cvmfsexec launcher."""
    return "%s/cvmfsexec" % _launcher_home(config, job_directory)


def _guarded(command: str, message: str, return_code_path: str) -> str:
    """Abort the job script with ``message`` if ``command`` exits non-zero.

    The preamble runs before the job command, which is what normally writes the
    return code file, so record the failure there too. Otherwise queued managers
    (which, unlike the unqueued manager, do not see the job script's exit status)
    report the job complete with no return code.
    """
    return "%s || { echo %s >&2; echo 1 > %s; exit 1; }" % (
        command,
        shlex.quote(message),
        shlex.quote(return_code_path),
    )


def setup_commands(config: CvmfsExecConfig, job_directory: str, return_code_path: str) -> List[str]:
    """Shell statements that prepare cvmfsexec before the job command runs.

    For ``mountrepo`` mode this reproduces the previously hand-maintained
    destination ``env``/``execute`` block: install the cvmfsexec launcher into
    the (absolute) per-job directory, bootstrap the ``.cvmfsexec`` dist tree, and
    mount each repository. Each step aborts the job script with a diagnostic on
    failure, and writes ``1`` to ``return_code_path``, rather than letting the
    job continue and die later on a missing image path. The matching unmount is
    registered separately as an EXIT handler (see :func:`add_exit_handlers`).

    For ``namespace`` mode the command is wrapped instead (see
    :func:`wrap_command`). The preamble installs and bootstraps the per-job
    launcher the same way, then exports the shell state that the wrap would
    otherwise drop across the ``/bin/bash -c`` boundary
    (:data:`NAMESPACE_EXPORT_COMMANDS`).

    Both modes run a per-job copy of the launcher, never the configured
    ``path`` itself. cvmfsexec keeps its state next to the launcher, in
    ``.cvmfsexec``: the namespace mount root (``mnt``, removed and rebuilt at
    every start), the cvmfs sockets and the cache workspace. A launcher shared
    by concurrent jobs, especially on a shared filesystem, lets one job's start
    remove the root that running jobs have pivoted into.

    ``job_directory`` is the absolute job directory (Pulsar knows it at
    job-script generation time), used directly instead of a ``$CVMFSEXEC_DIR``
    shell variable so the mount location matches the ``__PULSAR_JOB_DIRECTORY__``
    the client rewrites the container image path to.

    >>> c = parse({"path": "/opt/cvmfsexec", "repositories": ["data.galaxyproject.org"]})
    >>> for command in setup_commands(c, "/j", "/j/rc"):
    ...     print(command)
    cp /opt/cvmfsexec /j/cvmfsexec || { echo 'cvmfsexec: failed to install launcher' >&2; echo 1 > /j/rc; exit 1; }
    /j/cvmfsexec -v >/dev/null || { echo 'cvmfsexec: failed to bootstrap dist tree' >&2; echo 1 > /j/rc; exit 1; }
    [ -d /j/.cvmfsexec ] || { echo 'cvmfsexec: path is not a self-extracting distribution (makedist -o)' >&2; echo 1 > /j/rc; exit 1; }
    /j/.cvmfsexec/mountrepo data.galaxyproject.org || { echo 'cvmfsexec: failed to mount data.galaxyproject.org' >&2; echo 1 > /j/rc; exit 1; }

    >>> ns = parse({"mode": "namespace", "path": "/opt/cvmfsexec", "repositories": ["data.galaxyproject.org"]})
    >>> setup_commands(ns, "/jobs/7", "/jobs/7/rc")[3:]
    ['export TMP TEMP TMPDIR', 'export GALAXY_VIRTUAL_ENV _GALAXY_VIRTUAL_ENV GALAXY_LIB GALAXY_PYTHON', 'export -f _galaxy_setup_environment']
    """
    home = _launcher_home(config, job_directory)
    launcher = _launcher(config, job_directory)
    commands = []
    if config.launcher_dir:
        commands += [
            _guarded(
                '%s=$(mktemp -d "%s"/cvmfsexec-XXXXXX)' % (LAUNCHER_DIR_VARIABLE, config.launcher_dir),
                "cvmfsexec: failed to create a directory in launcher_dir",
                return_code_path,
            ),
            'echo "cvmfsexec: launcher in $%s" >&2' % LAUNCHER_DIR_VARIABLE,
        ]
    commands += [
        _guarded(
            "cp %s %s" % (shlex.quote(config.path), launcher),
            "cvmfsexec: failed to install launcher",
            return_code_path,
        ),
        _guarded(
            "%s -v >/dev/null" % launcher,
            "cvmfsexec: failed to bootstrap dist tree",
            return_code_path,
        ),
        # ``-v`` exits 0 without extracting when ``path`` is the ``cvmfsexec``
        # script of an unpacked distribution rather than the self-extracting one.
        _guarded(
            "[ -d %s/.cvmfsexec ]" % home,
            "cvmfsexec: path is not a self-extracting distribution (makedist -o)",
            return_code_path,
        ),
    ]
    if config.mode == MODE_NAMESPACE:
        return commands + NAMESPACE_EXPORT_COMMANDS
    mountrepo = "%s/.cvmfsexec/mountrepo" % job_directory
    for repository in config.repositories:
        commands.append(
            _guarded(
                "%s %s" % (shlex.quote(mountrepo), shlex.quote(repository)),
                "cvmfsexec: failed to mount %s" % repository,
                return_code_path,
            )
        )
    return commands


def add_exit_handlers(exit_handlers, config: CvmfsExecConfig, job_directory: str) -> None:
    """Add cvmfsexec cleanup to the job script's exit handlers.

    For ``mountrepo`` mode this unmounts everything mounted by
    :func:`setup_commands` when the job script exits. In ``namespace`` mode the
    mount namespace is torn down with the wrapped process; only a launcher copy
    under ``launcher_dir`` is removed.

    ``exit_handlers`` is a ``pulsar.managers.util.job_script.ExitHandlers`` (the
    generic collector); cvmfsexec only contributes to it rather than owning the
    EXIT-handling machinery.

    >>> from pulsar.managers.util.job_script import ExitHandlers
    >>> handlers = ExitHandlers()
    >>> c = parse({"path": "/opt/cvmfsexec", "repositories": ["singularity.galaxyproject.org"]})
    >>> add_exit_handlers(handlers, c, "/jobs/7")
    >>> handlers.commands
    ['/jobs/7/.cvmfsexec/umountrepo -a']
    >>> ns = parse({"mode": "namespace", "path": "/opt/cvmfsexec", "repositories": ["a"]})
    >>> add_exit_handlers(handlers, ns, "/jobs/7")
    >>> handlers.commands
    ['/jobs/7/.cvmfsexec/umountrepo -a']
    """
    if config.mode != MODE_MOUNTREPO:
        if config.launcher_dir:
            exit_handlers.add(
                'if [ -n "${%s:-}" ]; then rm -rf %s; fi' % (LAUNCHER_DIR_VARIABLE, _launcher_home(config, job_directory))
            )
        return
    exit_handlers.add("%s -a" % shlex.quote("%s/.cvmfsexec/umountrepo" % job_directory))


def wrap_command(config: CvmfsExecConfig, command: str, job_directory: str) -> str:
    """Wrap the job command to run under cvmfsexec for ``namespace`` mode.

    The whole command is executed under ``<job_directory>/cvmfsexec <repos> --
    /bin/bash -c ...`` (or the copy under ``launcher_dir``) so the real
    ``/cvmfs`` is available throughout. The launcher is the per-job copy
    installed by :func:`setup_commands`.
    ``mountrepo`` mode returns the command unchanged (its repositories are
    mounted by the preamble).

    The shell state the wrapped command needs (``TMP*``, ``GALAXY_*``, and the
    ``_galaxy_setup_environment`` function) is exported by the namespace-mode
    preamble (:func:`setup_commands`) so it crosses into the wrapped shell.

    >>> c = parse({"mode": "namespace", "path": "/opt/cvmfsexec", "repositories": ["data.galaxyproject.org"]})
    >>> wrap_command(c, "run_tool --flag", "/jobs/7")
    "/jobs/7/cvmfsexec data.galaxyproject.org -- /bin/bash -c 'run_tool --flag'"
    """
    if config.mode != MODE_NAMESPACE:
        return command
    repositories = " ".join(shlex.quote(repository) for repository in config.repositories)
    return "%s %s -- /bin/bash -c %s" % (
        _launcher(config, job_directory),
        repositories,
        shlex.quote(command),
    )
