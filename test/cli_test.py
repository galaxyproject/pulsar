from types import SimpleNamespace

from pulsar.managers import status
from pulsar.managers.queued_cli import _CLI_STATE_TO_STATUS
from pulsar.managers.util.cli import factory
from pulsar.managers.util.cli.job import job_states


class _NoAccountingShell:
    def execute(self, command):
        return SimpleNamespace(stdout="", stderr="Slurm accounting storage is disabled\n", returncode=1)


def test_torque_cli():
    job_params = {
        "plugin": "Torque",
        "Priority": "4",
    }
    job = __build_job_interface(job_params)

    command = job.submit("/tmp/path/test.sh")
    assert command == "qsub /tmp/path/test.sh"

    command = job.submit("/tmp/path/test.sh", native_specification="-l nodes=1:ppn=4")
    assert command == "qsub -l nodes=1:ppn=4 /tmp/path/test.sh"

    command = job.delete("5")
    assert command == "qdel 5"

    command = job.get_status()
    assert command == "qstat -x"

    job_script_kwargs = job.job_script_kwargs("/tmp/1/o", "/tmp/1/e", "my_job")
    headers = job_script_kwargs["headers"]
    # Verify priority from job params pass through
    assert "#PBS -p 4" in headers

    # Verify it just skips invalid status...
    assert job.parse_status("Warning: Network Problem.", ["24", "25"]) is None

    output = "<Data><Job><Job_Id>24</Job_Id><job_state>Q</job_state></Job>"
    output += "<Job><Job_Id>25</Job_Id><job_state>E</job_state></Job>"
    output += "<Job><Job_Id>26</Job_Id><job_state>E</job_state></Job></Data>\n"
    status_dict = job.parse_status(output, ["24", "25"])
    assert status_dict["24"] == "queued"
    assert status_dict["25"] == "running"
    assert "26" not in status_dict


def test_slurm_cli():
    job_params = {
        "plugin": "Slurm",
        "ncpus": 5
    }
    job = __build_job_interface(job_params)

    command = job.submit("/tmp/path/test.sh")
    assert command == "sbatch /tmp/path/test.sh"

    command = job.submit("/tmp/path/test.sh", native_specification="--partition=milan --mem=20G -t 4-0")
    assert command == "sbatch --partition=milan --mem=20G -t 4-0 /tmp/path/test.sh"

    command = job.get_status()
    assert command == '''squeue -a -o '%A %t\''''

    command = job.get_single_status("4")
    assert command == '''squeue -a -t all -o '%A %t' -j 4'''

    job_script_kwargs = job.job_script_kwargs("/tmp/1/o", "/tmp/1/e", "my_job")
    headers = job_script_kwargs["headers"]
    assert "#SBATCH -o /tmp/1/o" in headers
    assert "#SBATCH -e /tmp/1/e" in headers
    assert "#SBATCH -J my_job" in headers
    assert "#SBATCH -c 5" in headers

    output = """JOBID ST\n24 PD\n25 R\n26 F\n"""
    status_dict = job.parse_status(output, ["24", "25"])

    assert status_dict["24"] == "queued"
    assert status_dict["25"] == "running"
    assert "26" not in status_dict

    status = job.parse_single_status("slurm_load_jobs error: Invalid job id specified", "34", _NoAccountingShell())
    assert status == "complete"

    status = job.parse_single_status("JOBID ST\n26 F\n", "26", _NoAccountingShell())
    assert status == "failed"


def test_lsf_cli_submit():
    job = __build_job_interface({"plugin": "LSF"})
    parse_job_id = "| awk '{ print $2}' | sed 's/[<>]//g'"

    command = job.submit("/tmp/path/test.sh")
    assert command == f"bsub </tmp/path/test.sh {parse_job_id}"

    command = job.submit("/tmp/path/test.sh", native_specification='-q long -R "rusage[mem=4096]"')
    assert command == f"bsub -q long -R 'rusage[mem=4096]' </tmp/path/test.sh {parse_job_id}"


def test_slurm_torque():
    job_params = {
        "plugin": "SlurmTorque",
    }
    job = __build_job_interface(job_params)

    command = job.submit("/tmp/path/test.sh")
    assert command == "qsub /tmp/path/test.sh"

    command = job.get_status()
    assert command == "qstat"

    output = """Job ID              Jobname          Username        Time     S Queue          \n"""
    output += """24                  script.sh        john            00:00:00 R debug          \n"""
    output += """27                  script2.sh        mary            00:00:00 R debug          \n"""
    stats = job.parse_status(output, ["24", "25"])
    assert stats.get("24", None) == "running", stats
    assert "25" not in stats


def test_cli_state_to_pulsar_status():
    # The CLI plugins (shared with Galaxy) speak job_states; the queued_cli
    # manager must translate them into Pulsar's status vocabulary regardless of
    # how job_states is bound (galaxy.model.Job.states vs Pulsar's fallback).
    assert _CLI_STATE_TO_STATUS[job_states.OK] == status.COMPLETE
    assert _CLI_STATE_TO_STATUS[job_states.RUNNING] == status.RUNNING
    assert _CLI_STATE_TO_STATUS[job_states.QUEUED] == status.QUEUED
    assert _CLI_STATE_TO_STATUS[job_states.ERROR] == status.FAILED


def __build_job_interface(job_params):
    cli_interface = factory.build_cli_interface()
    _, job = cli_interface.get_plugins({}, job_params)
    return job
