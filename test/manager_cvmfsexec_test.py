"""Manager-level tests for cvmfsexec integration.

Mostly exercises job-script generation (``_setup_job_file``) directly rather
than launching jobs, so the assertions are deterministic and do not depend on
the execution environment. The namespace isolation test runs jobs against a
fake cvmfsexec launcher.
"""
import os
import shutil
import subprocess
import tempfile

from pulsar.managers.unqueued import Manager
from .test_utils import (
    BaseManagerTestCase,
    wait_for,
)

MOUNTREPO_CONFIG = {
    "path": "/opt/cvmfsexec",
    "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
}
NAMESPACE_CONFIG = {
    "mode": "namespace",
    "path": "/opt/cvmfsexec",
    "repositories": ["data.galaxyproject.org", "singularity.galaxyproject.org"],
}
# Stands in for a self-extracting cvmfsexec: every invocation extracts the
# ``.cvmfsexec`` tree next to the launcher, ``-v`` then exits, and a run records
# which launcher it was before running the command after ``--`` (the
# repositories are ignored).
FAKE_CVMFSEXEC = """#!/bin/bash
here="$(cd "$(dirname "$0")" && pwd -P)"
base="$here/.cvmfsexec"
mkdir -p "$base"
[ "$1" = "-v" ] && exit 0
echo "$here/$(basename "$0")" > "$base/launched_as"
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""
SINGULARITY_COMMAND = (
    "singularity exec /cvmfs/singularity.galaxyproject.org/all/img "
    "tool --ref /cvmfs/data.galaxyproject.org/genome.fa"
)


class CvmfsExecManagerTest(BaseManagerTestCase):

    def _script_for(self, command, manager_kwds=None, setup_params=None):
        """Return (script_contents, absolute_job_directory)."""
        manager = Manager("_default_", self.app, **(manager_kwds or {}))
        job_id = manager.setup_job("300", "tool1", "1.0.0")
        job_dir = manager.job_directory(job_id).job_directory
        try:
            script_path = manager._setup_job_file(job_id, command, setup_params=setup_params)
            with open(script_path) as fh:
                return fh.read(), job_dir
        finally:
            manager.clean(job_id)

    def test_disabled_by_default_is_noop(self):
        contents, _ = self._script_for(SINGULARITY_COMMAND)
        # No cvmfsexec machinery, no EXIT handler, and no wrap when unconfigured.
        assert "mountrepo" not in contents  # also covers umountrepo
        assert "_galaxy_on_exit() {" not in contents  # no EXIT handler defined
        assert "trap _galaxy_on_exit EXIT" not in contents  # no EXIT trap set
        assert "-- /bin/bash -c" not in contents  # no namespace wrap
        assert "/opt/cvmfsexec" not in contents  # no configured install copied
        assert "/cvmfs/singularity.galaxyproject.org/all/img" in contents

    def test_mountrepo_preamble(self):
        contents, job_dir = self._script_for(SINGULARITY_COMMAND, manager_kwds={"cvmfsexec": MOUNTREPO_CONFIG})
        # Mount preamble uses the absolute job directory (no $CVMFSEXEC_DIR).
        assert f"cp /opt/cvmfsexec {job_dir}/cvmfsexec" in contents
        assert f"{job_dir}/.cvmfsexec/mountrepo data.galaxyproject.org" in contents
        assert f"{job_dir}/.cvmfsexec/mountrepo singularity.galaxyproject.org" in contents
        assert "CVMFSEXEC_DIR" not in contents
        # Unmount runs from the single generation-time EXIT handler.
        assert "_galaxy_on_exit() {" in contents
        assert f"{job_dir}/.cvmfsexec/umountrepo -a" in contents
        assert "trap _galaxy_on_exit EXIT" in contents
        # Mounts abort the job with a diagnostic on failure.
        assert (
            f"|| {{ echo 'cvmfsexec: failed to mount data.galaxyproject.org' >&2; echo 1 > {job_dir}/return_code; exit 1; }}"
        ) in contents
        # The container image path is NOT rewritten here - in mountrepo mode that
        # is a Galaxy file_actions rewrite rule. The command passes through as-is.
        assert SINGULARITY_COMMAND in contents
        assert ".cvmfsexec/dist/cvmfs/singularity" not in contents
        # Preamble is injected into the template (after dir prep, before cd).
        assert contents.index("cp /opt/cvmfsexec") < contents.index("\ncd ")

    def test_namespace_exports_and_wraps(self):
        contents, job_dir = self._script_for(SINGULARITY_COMMAND, manager_kwds={"cvmfsexec": NAMESPACE_CONFIG})
        # Namespace preamble exports the shell state the wrap would otherwise drop.
        assert "export TMP TEMP TMPDIR" in contents
        assert "export -f _galaxy_setup_environment" in contents
        # The launcher is copied into the job directory and bootstrapped there.
        assert f"cp /opt/cvmfsexec {job_dir}/cvmfsexec" in contents
        assert f"{job_dir}/cvmfsexec -v >/dev/null" in contents
        # The whole job command is wrapped to run under the job's own launcher.
        assert (
            f"{job_dir}/cvmfsexec data.galaxyproject.org singularity.galaxyproject.org -- /bin/bash -c '"
        ) in contents
        assert "/opt/cvmfsexec data.galaxyproject.org" not in contents
        assert contents.index(f"cp /opt/cvmfsexec {job_dir}/cvmfsexec") < contents.index("-- /bin/bash -c")
        # No bind-mount preamble in namespace mode.
        assert "mountrepo" not in contents

    def test_namespace_jobs_do_not_share_cvmfsexec_state(self):
        # cvmfsexec keeps its state next to the launcher (.cvmfsexec/mnt is removed
        # and rebuilt at every start), so concurrent jobs must not share one.
        shared_dir = tempfile.mkdtemp()
        try:
            launcher = os.path.join(shared_dir, "cvmfsexec")
            with open(launcher, "w") as fh:
                fh.write(FAKE_CVMFSEXEC)
            os.chmod(launcher, 0o755)
            config = dict(NAMESPACE_CONFIG, path=launcher)
            manager = Manager("_default_", self.app, cvmfsexec=config)
            launched = []
            for galaxy_id in ("301", "302"):
                job_id = manager.setup_job(galaxy_id, "tool1", "1.0.0")
                manager.launch(job_id, "echo ran > ../metadata/tool_stdout")
                launched.append(job_id)
            for job_id in launched:
                wait_for(
                    lambda job_id=job_id: manager.get_status(job_id),
                    "the job to complete",
                    until=lambda status: status in ["complete", "failed", "cancelled"],
                    timeout=30,
                )
                job_dir = manager.job_directory(job_id).job_directory
                assert manager.return_code(job_id) == 0, manager.job_stderr_contents(job_id)
                assert manager.stdout_contents(job_id) == b"ran\n"
                with open(os.path.join(job_dir, ".cvmfsexec", "launched_as")) as fh:
                    assert fh.read().strip() == os.path.join(os.path.realpath(job_dir), "cvmfsexec")
                manager.clean(job_id)
            # The configured launcher was only copied, never extracted or run in place.
            assert os.listdir(shared_dir) == ["cvmfsexec"]
        finally:
            shutil.rmtree(shared_dir)

    def test_namespace_launcher_dir_runs_outside_job_directory(self):
        shared_dir = tempfile.mkdtemp()
        local_dir = tempfile.mkdtemp()
        try:
            launcher = os.path.join(shared_dir, "cvmfsexec")
            with open(launcher, "w") as fh:
                fh.write(FAKE_CVMFSEXEC)
            os.chmod(launcher, 0o755)
            config = dict(NAMESPACE_CONFIG, path=launcher, launcher_dir=local_dir)
            manager = Manager("_default_", self.app, cvmfsexec=config)
            job_id = manager.setup_job("303", "tool1", "1.0.0")
            job_dir = manager.job_directory(job_id).job_directory
            manager.launch(job_id, "echo ran > ../metadata/tool_stdout")
            wait_for(
                lambda: manager.get_status(job_id),
                "the job to complete",
                until=lambda status: status in ["complete", "failed", "cancelled"],
                timeout=30,
            )
            assert manager.return_code(job_id) == 0, manager.job_stderr_contents(job_id)
            assert manager.stdout_contents(job_id) == b"ran\n"
            assert not os.path.exists(os.path.join(job_dir, ".cvmfsexec"))
            assert not os.path.exists(os.path.join(job_dir, "cvmfsexec"))
            assert os.listdir(local_dir) == []
            assert ("cvmfsexec: launcher in %s/cvmfsexec-" % local_dir).encode() in manager.job_stderr_contents(job_id)
            manager.clean(job_id)
        finally:
            shutil.rmtree(shared_dir)
            shutil.rmtree(local_dir)

    def test_failed_preamble_writes_return_code(self):
        # Queued managers take the return code from the file the job command
        # writes; a preamble failure exits before the command, so the preamble
        # must write it.
        manager = Manager("_default_", self.app, cvmfsexec=dict(NAMESPACE_CONFIG, path="/nonexistent/cvmfsexec"))
        job_id = manager.setup_job("303", "tool1", "1.0.0")
        try:
            script_path = manager._setup_job_file(job_id, "echo ran")
            result = subprocess.run(["/bin/bash", script_path], capture_output=True, text=True)
            assert result.returncode == 1
            assert "cvmfsexec: failed to install launcher" in result.stderr
            assert "ran" not in result.stdout
            assert manager.return_code(job_id) == 1
        finally:
            manager.clean(job_id)

    def test_unpacked_launcher_is_rejected(self):
        # ``path`` pointing at the cvmfsexec script of an unpacked distribution
        # copies only the script, which does not extract anything.
        launcher_dir = tempfile.mkdtemp()
        try:
            launcher = os.path.join(launcher_dir, "cvmfsexec")
            with open(launcher, "w") as fh:
                fh.write("#!/bin/bash\nexit 0\n")
            os.chmod(launcher, 0o755)
            manager = Manager("_default_", self.app, cvmfsexec=dict(NAMESPACE_CONFIG, path=launcher))
            job_id = manager.setup_job("304", "tool1", "1.0.0")
            try:
                script_path = manager._setup_job_file(job_id, "echo ran")
                result = subprocess.run(["/bin/bash", script_path], capture_output=True, text=True)
                assert result.returncode == 1
                assert "path is not a self-extracting distribution" in result.stderr
                assert manager.return_code(job_id) == 1
            finally:
                manager.clean(job_id)
        finally:
            shutil.rmtree(launcher_dir)

    def test_setup_params_override_takes_precedence(self):
        override = {
            "path": "/scratch/cvmfsexec",
            "repositories": ["singularity.galaxyproject.org"],
        }
        contents, job_dir = self._script_for(
            SINGULARITY_COMMAND,
            manager_kwds={"cvmfsexec": MOUNTREPO_CONFIG},
            setup_params={"cvmfsexec": override},
        )
        # Override install path used; the manager-default data repo is not mounted.
        assert f"cp /scratch/cvmfsexec {job_dir}/cvmfsexec" in contents
        assert f"{job_dir}/.cvmfsexec/mountrepo data.galaxyproject.org" not in contents
        assert f"{job_dir}/.cvmfsexec/mountrepo singularity.galaxyproject.org" in contents
