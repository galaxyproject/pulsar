.. _job_managers:

-------------------------------
Job Managers
-------------------------------

By default the Pulsar will maintain its own queue of jobs. Under Linux
however, Pulsar can be configured to maintain multiple such queues with
different properties or to delegate to external job queues (via DRMAA_,
qsub/qstat CLI commands, or Condor_).

To configure job managers, uncomment the ``managers`` section of ``app.yml``
and modify it as needed. For instance, the default job manager corresponds to
a configuration of

.. code-block:: YAML

    managers:
      _default_:
        type: queued_python
        num_concurrent_jobs: 1

The ``type`` of ``queued_python`` is indicating that the jobs are queued but
that the queue is managed locally by Pulsar. Other possible values for
``type`` include ``queued_drmaa``, ``queued_condor``, ``queued_htcondor``,
``queued_cli``, ``queued_external_drmaa`` (examples of each follow).

Named Managers
-------------------------------

The ``managers`` section can contain any number of named managers. For example::

    managers:
      _default_:
        type: queued_python
        num_concurrent_jobs: 1

      example:
        type: queued_python
        num_concurrent_jobs: "*"

In this instance, Pulsar creates a second named queued (``example``) that will
run as many concurrent jobs as the server has cores. The Galaxy Pulsar url
should have ``/managers/example`` appended to it to use a named manager such
as this.

DRMAA
-------------------------------

The ``queued_python`` manager type is easy to configure but has serious
limitations - for instance jobs running when Pulsar is restarted will be lost.
For these reasons it is best to configure a real external job manager when
possible.

Likely the cleanest way to interface with an external queueing system is going
to be DRMAA_. This method will likely work with Slurm_, PBS Torque_, LSF_,
etc.... In this case, one should likely setup a ``local_env.sh`` file and
update it to set ``DRMAA_LIBRARY_PATH`` to point to the correct
``libdrmaa.so`` file. Also, the Python ``drmaa`` module must be installed
(e.g. via ``pip install drmaa``).::

    managers:
      _default_:
        type: queued_drmaa
        native_specification: "-P bignodes -R y -pe threads 8"

Here the optional ``native_specification`` is going to depend on the underlying job
manager.

On Slurm use ``type: queued_slurm`` instead. It takes the same options and is what
lets Galaxy's job resubmission act on ``memory_limit_reached`` and
``walltime_reached``: DRMAA only reports that a job failed, so this manager asks
``scontrol`` (or ``sacct``) why and reports that to Galaxy. The Slurm commands must be
available to the Pulsar server.

In addition to the default dependencies described in the installation
documentation, a DRMAA library will need to be installed and the python
dependency ``drmaa`` will need to be installed as well to use the
``queued_drmaa`` manager. This can be done by activating Pulsar's virtual environment and running::

    pip install drmaa

If you are using DRMAA, be sure to define ``DRMAA_LIBRARY_PATH`` in Pulsar's
``local_env.sh`` file.

HTCondor
-------------------------------

Condor_ can be used as a backend through either of two managers.
``queued_htcondor`` talks to the scheduler through HTCondor's version 2 Python
bindings; ``queued_condor`` runs ``condor_submit``/``condor_rm`` and determines
job state by scraping the text of the job event log.

Prefer ``queued_htcondor`` unless the ``htcondor2`` package cannot be installed
alongside Pulsar.  It is not merely the newer of the two - it reports outcomes
``queued_condor`` cannot see:

* Held jobs.  ``queued_condor`` never inspects hold events, so a job held for
  exceeding its memory or wall time stays ``queued`` indefinitely.
  ``queued_htcondor`` classifies the hold and bounds it.  A hold is not by
  itself terminal: the pool may release the job on its own, and sites commonly
  configure ``periodic_release`` to retry a held job - at times against a raised
  ``request_memory``, so that the retry succeeds where the first attempt was
  held.  Failing on the hold reason alone would pre-empt that policy, so a held
  job stays ``queued`` and is failed only once it has either stayed held for
  ``held_grace_seconds`` without a release, or been held ``max_held_count``
  separate times - thrashing the grace window cannot catch, because each release
  restarts it.  A release resets both.  When the job is finally failed, the
  classified hold reason supplies the message naming the limit to raise.
* Jobs removed from the queue, jobs killed for using too much memory, and jobs
  whose script could not be executed - all reported as ``complete`` by
  ``queued_condor``.
* A missing job event log, also reported as ``complete`` by ``queued_condor``.

``queued_htcondor`` can additionally submit to a remote collector or schedd and
hold jobs that exceed a wall time; ``queued_condor`` submits only through the
local command line.  Both build their submit description the same way, so
``submit_``-prefixed options carry over unchanged between them.

Python bindings (``queued_htcondor``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This manager reads the job event log with ``htcondor2.JobEventLog`` rather than
by scraping its text.  It shares its HTCondor support code with Galaxy's
``htcondor`` job runner, so hold classification and failure reporting behave
the same whether or not a job travelled through Pulsar.

It requires the ``htcondor2`` package::

    pip install htcondor2

::

    managers:
      _default_:
        type: queued_htcondor
        # Optional attributes...
        submit_universe: vanilla
        submit_request_memory: 32
        submit_request_cpus: 4
        submit_requirements: 'OpSys == "LINUX" && Arch =="INTEL"'
        # Wall time after which HTCondor holds the job (also accepts
        # MM:SS, HH:MM:SS, D-HH:MM:SS or a plain number of seconds).
        request_walltime: "24:00:00"
        # Fail a job held this many times without being released (0 disables).
        max_held_count: 3
        # Fail a job that stays held this long without being released. Give a
        # pool that releases held jobs itself room to do so before giving up.
        held_grace_seconds: 300
        # Remote collector/schedd and an alternate HTCondor configuration.
        htcondor_collector: collector.example.org:9618
        htcondor_schedd: schedd.example.org
        htcondor_config: /etc/condor/remote.config

``request_walltime``, ``max_held_count`` and ``held_grace_seconds`` configure
this manager rather than HTCondor and are never submitted; they can also be set
per job from the Galaxy destination as ``submit_request_walltime``,
``submit_max_held_count`` and ``submit_held_grace_seconds``.

Because ``htcondor2`` reads its configuration once per process, setting
``htcondor_config`` makes the manager route submissions through a helper
subprocess started with that ``CONDOR_CONFIG``; leaving it unset talks to the
schedd in-process using Pulsar's own HTCondor configuration.

Command line (``queued_condor``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This manager requires the HTCondor command-line tools on Pulsar's ``PATH`` but
no Python dependency beyond Pulsar's own.

::

    managers:
      _default_:
        type: queued_condor
        # Optional attributes...
        submit_universe: vanilla
        submit_request_memory: 32
        submit_requirements: 'OpSys == "LINUX" && Arch =="INTEL"'
        submit_rank: "Memory >= 64"

This would set universe, request_memory, requirements, and rank in the condor
submission file to the specified values. For more information on condor
submission files see the `HTCondor quickstart
<http://research.cs.wisc.edu/htcondor/quick-start.html>`__ for more
information.

CLI
-------------------------------

Pulsar can manage jobs via command-line execution of ``qsub``, ``qdel``,
``stat`` on the local machine.

::

    managers:
      _default_:
        type: queued_cli
        job_plugin: Torque

``job_plugin`` can also be ``Slurm`` (to use ``srun``, etc...) or
``SlurmTorque`` (to use the Slurm variant of ``qsub``, etc...).

Galaxy can size each job by setting ``submit_native_specification`` on the
destination, for example ``--partition=long --cpus-per-task=4 --mem=20G``.
Pulsar adds these arguments to the submit command (``sbatch``, ``qsub`` or
``bsub``), so they must be ones that command accepts. Quotes group words, as in
``--comment='two words'``, but nothing else is interpreted by a shell: ``$HOME``
is passed on as written.

Arguments on the command line take precedence over the directives Pulsar writes
to the job script from ``job_*`` options such as ``job_partition``. To not let
Galaxy choose, set ``native_specification`` on the manager. It is then used for
every job instead of what Galaxy sends, and an empty value leaves just the
``job_*`` options.

::

    managers:
      _default_:
        type: queued_cli
        job_plugin: Slurm
        native_specification: "--partition=galaxy --time=1-0"

Pulsar can also login into a remote host before executing these commands if
the job manager is not accessible from the Pulsar host.

::

    managers:
      _default_:
        type: queued_cli
        job_plugin: Torque
        shell_plugin: SecureShell
        shell_hostname: queuemanager
        shell_username: queueuser

This will login to ``queuemanager`` as user ``queueuser`` to submit jobs. Be
sure keyless SSH between Pulsar and the remote host is configured in this
case.


Run-As-Real User DRMAA
-------------------------------

All of the proceeding will run jobs as the same operating system user that
Pulsar is running as. The ``queued_external_drmaa`` manager type will actually
run DRMAA jobs via the user requested by the client (e.g. the Galaxy user).

::

    managers:
      _default_:
        type: queued_external_drmaa
        production: true
        # Following are optional - should leave as defaults in most cases.
        #chown_working_directory_script: scripts/chown_working_directory.bash
        #drmaa_kill_script: scripts/drmaa_kill.bash
        #drmaa_launch_script: scripts/drmaa_launch.bash
        #user_mapping_script:
        #user_mapping_timeout: 30

Additionally, set ``submit_user`` to ``$__user_name__`` in Galaxy's Pulsar job
destination. See Galaxy's `sample job configuration
<https://github.com/galaxyproject/galaxy/blob/dev/lib/galaxy/config/sample/job_conf.sample.yml>`__.


A script that maps the user name Pulsar receives from the Galaxy server onto a user
name on the target system can be configured with the optional parameter
``user_mapping_script``. The script receives the client-supplied name as a single
positional argument and should print the mapped name to stdout. If a mapping is not
possible it should exit with a non-zero status and print an error message to stderr,
which Pulsar logs.

The mapped name is passed to ``sudo -u`` and to the working-directory chown, so it is
validated before use: it must match ``[A-Za-z0-9._][A-Za-z0-9._-]*``. A script that
exits successfully but prints nothing, or prints a name outside that set, fails the
job rather than falling through to an unintended account. The script must return within
``user_mapping_timeout`` seconds (default 30).

More Options
-------------------------------

Most managers can override the ``staging_directory`` used by setting this
property in its configuration section.

The ``min_polling_interval: 0.5`` option can be set on any manager to control
how frequently Pulsar will poll the resource manager for job updates.

For staging actions initiated by Pulsar (e.g. when driving Pulsar by message queue) - the following parameters can be set to control retrying these actions (if they) fail. (XXX_max_retries=-1 => no retry, XXX_max_retries=0 => retry forever -
this may be a bit counter-intuitive but is consistent with Kombu_.

::

    preprocess_action_max_retries: -1
    preprocess_action_interval_start: 2
    preprocess_action_interval_step: 2
    preprocess_action_interval_max: 30
    postprocess_action_max_retries: -1
    postprocess_action_interval_start: 2
    postprocess_action_interval_step: 2
    postprocess_action_interval_max: 30

These retries are for transfers that fail. An output file that does not exist
is not retried with them: the tool did not write it, or was killed before it
could. Pulsar instead checks again ``output_collection_retries`` times (default
``3``; ``0`` disables the checks), waiting 2 seconds and re-reading the output's
directory before each check, in case the Pulsar host's NFS client has not yet
seen a file the compute node just wrote. The checks run once per directory:
after they have re-read it, a later missing output there fails at once. They
are skipped when the tool exited with a non-zero code. A ``from_work_dir``
output that is still missing is treated as a tool failure. A regular output the
tool did not write is not in the output directory listing, so Pulsar never
tries to stage it out.

This manager option applies only to outputs Pulsar stages out itself, such as
with ``remote_transfer``. Galaxy's destination parameter of the same name (see
:doc:`galaxy_conf`) applies only to outputs Galaxy collects with ``copy`` or
``hardlink``; setting it in Galaxy does not change Pulsar's checks.

Each staged file has its own retries, so a long Galaxy outage fails jobs. To
hold staging until Galaxy is back::

    staging_pause_file: /path/to/staging_paused   # default <persistence_directory>/staging_paused
    staging_circuit_failures: 10
    staging_circuit_probe_interval: 60

See :doc:`error_handling` for how these work.


.. _DRMAA: http://www.drmaa.org/
.. _Condor: http://research.cs.wisc.edu/htcondor/
.. _Slurm: http://slurm.schedmd.com/
.. _Torque: http://www.adaptivecomputing.com/products/open-source/torque/
.. _LSF: http://www-03.ibm.com/systems/platformcomputing/products/lsf/
.. _Kombu: https://kombu.readthedocs.org/en/latest/
