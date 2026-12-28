.. :changelog:

History
-------

.. to_doc

---------------------
0.16.8.dev0
---------------------
* Add a ``staging_manifest_callback`` argument to ``submit_job``. It is called
  before launch with the source paths the remote Pulsar will fetch from the
  client's files endpoint by path (``remote_transfer`` and
  ``remote_transfer_tus`` setup actions), so the client can serve only those
  paths. `Pull Request 563`_
* Match ``prefix`` file action paths on whole path segments: ``/data/ref``
  matches ``/data/ref`` and ``/data/ref/x`` but no longer ``/data/refX``.
  `Pull Request 563`_
* Resolve ``..`` segments in tool directory and unstructured paths found in
  the command line and config files before staging them, and skip any that
  leave the tool directory or the mapped path. ``depth`` expansion of
  ``prefix``, ``glob`` and ``regex`` file actions no longer climbs above the
  mapped directory; a ``prefix`` naming a file stages just that file.
  `Pull Request 563`_
* Stage unstructured paths that Galaxy maps from tool parameters to a staging
  file action instead of failing with a ``TypeError``, and stage them from
  their normalized path, the one the file action matched. `Pull Request 563`_



---------------------
0.16.7 (2026-12-28)
---------------------

* Reconnect an AMQP consumer when its heartbeat finds the broker gone, instead
  of logging an error and leaving the consumer on the dead connection, where
  it consumed nothing more and, over TLS, could not stop. `Pull Request 604`_


---------------------
0.16.6 (2026-12-15)
---------------------
* Upload a job's outputs to targets Galaxy issues, such as presigned object
  store URLs, so that no object store credentials reach the job. Job configs
  report an ``object_store_staging_directory`` for the metadata step to write
  the outputs to, and a launch's ``output_targets_url`` tells postprocessing
  where to ask for the targets. Uploads are single PUTs or multipart, through a
  new ``put_file`` transport; a multipart target's parts upload up to its
  ``max_concurrency`` at once. `Pull Request 572`_
* Pass ``submit_native_specification`` from Galaxy to the submit command of
  ``queued_cli`` managers, which ignored it before (thanks to `@dSizovs`_).
  **Note:** a destination that already sets it for such a manager now has it
  applied, over the manager's ``job_*`` options, and submission fails if the
  scheduler rejects it. Set ``native_specification`` on the manager to ignore
  what Galaxy sends. `Pull Request 560`_
* Hold staging during a Galaxy outage instead of failing jobs. Staging stops
  while ``<persistence_directory>/staging_paused`` exists. The new
  ``staging_circuit_failures`` option holds transfers to a host that is down.
  Held transfers do not use their retries. `Pull Request 602`_
* Accept request parameters in a form body, and the private token in an
  ``X-Pulsar-Private-Token`` header, as well as in the query string. Set
  ``send_params_in_body: true`` in a job destination to have the client send
  a job's launch parameters (command line, environment, staging
  configuration) in the request body, so long jobs no longer run into the
  request line limits of web servers and proxies. The server must be 0.16.6
  or newer. `Pull Request 603`_



---------------------
0.16.5 (2026-12-12)
---------------------
* Acknowledge an AMQP status update only after Galaxy has handled it. If
  Galaxy's callback raised, for instance on a dead database connection, the
  update was already acknowledged and recorded as handled, so Pulsar stopped
  republishing it and the job stayed ``queued`` or ``running`` in Galaxy. A
  failed update is now republished every ``amqp_ack_republish_time`` until
  Galaxy handles it. **Note:** an update that fails every time, such as one for
  a job deleted from Galaxy's database, is now republished and logged each
  time instead of being dropped once. `Pull Request 601`_
* Keep HTTP error bodies out of files downloaded with the curl transport.
  After a transient 5xx, the retry resumed from the size of the error page, so
  a server that honours ``Range`` (for example an object store behind Galaxy's
  ``object_store_staging: redirect``) produced a file of the right size that
  started with the error page. `Pull Request 599`_
* Leave URL queries, which carry Galaxy's job key or a URL's signature, out of
  Pulsar's logs and job error messages: errors and log lines of the curl and
  requests transports, tus upload errors, the staging action descriptions
  logged on retries, and the warning for a refused output upload (thanks to
  `@nuwang`_). `Pull Request 600`_
* Add ``launcher_dir`` to cvmfsexec ``namespace`` mode, so each job's launcher
  copy, mount root, sockets and default cache can live on node-local disk
  instead of a shared job directory (thanks to `@dSizovs`_).
  `Pull Request 598`_
* Write ``staging_directory`` and ``persistence_directory`` beside the
  credentials file into the ``app.yml`` that ``pulsar-config`` writes with
  ``--register-with-galaxy``, ``--login`` or ``--mq --relay-url``. Before, Pulsar
  fell back to directories relative to where it was started
  (thanks to `@dSizovs`_). `Pull Request 564`_



---------------------
0.16.4 (2026-12-03)
---------------------
* Report why a job failed while staging its files. Pulsar now sets the runner
  state ``input_staging_failed`` (the job never ran) or
  ``output_staging_failed`` (the job ran, but its outputs could not be staged
  out), with a message naming the file and the HTTP status or error kind, so
  Galaxy can show the reason and resubmit rules can match on it. The message
  never includes the staging URL, which carries the job key. A job whose input
  staging failed can now be resubmitted to the same Pulsar instead of being
  reported as ``preprocessing`` until Galaxy gives up, and launch failures are
  written to the job's stderr. `Pull Request 593`_
* Don't run a missing output through the ``postprocess_action_*`` backoff
  retries when Pulsar stages outputs out itself. A failed job with missing
  ``from_work_dir`` outputs no longer spends minutes retrying while holding a
  ``postprocess_max_concurrent`` slot. A missing output gets a bounded NFS
  re-check instead (none when the tool exited non-zero), set with the new
  ``output_collection_retries`` manager option (default ``3``, ``0`` disables
  it). A negative ``output_collection_retries`` destination parameter no
  longer skips Galaxy-side copy and hardlink output collection.
  `Pull Request 592`_
* Run a per-job copy of the cvmfsexec launcher in ``namespace`` mode, as
  ``mountrepo`` mode already does, so concurrent jobs no longer remove each
  other's mount root ("Stale file handle" errors, and jobs reported ok without
  an exit code). A failed cvmfsexec preamble now records return code ``1``.
  **Note:** each namespace-mode job now copies and extracts the launcher, and
  starts with an empty cvmfs cache unless an alien cache or
  ``CVMFS_CACHE_BASE`` is configured. `Pull Request 595`_
* Keep the AMQP acknowledgement manager thread alive when another job handler
  sharing the ``persistence_directory`` acknowledges a message during its scan.
  A ``KeyError`` used to end the thread, so that handler stopped republishing
  unacknowledged messages until restarted. `Pull Request 596`_
* Treat a Slurm job that aged out of ``scontrol`` as finished when ``sacct``
  reports "Slurm accounting storage is disabled" in lower case, instead of
  logging a traceback on every poll and reporting the job as failed.
  `Pull Request 591`_
* Collect a ``from_work_dir`` glob output only when it matches exactly one
  file, as Galaxy's job script does, instead of returning an empty dataset
  when nothing matches or taking the first of several matches.
  `Pull Request 594`_



---------------------
0.16.3 (2026-11-22)
---------------------
* Stage inputs from URLs issued by Galaxy. An input can carry a ``url``, and
  an extra files directory a manifest mapping each file to its URL; the
  ``remote_transfer`` and ``remote_transfer_tus`` actions fetch from these
  instead of building a URL from ``files_endpoint``, so inputs no longer need
  to be on Galaxy's disk (thanks to `@nuwang`_). `Pull Request 553`_
* Keep the execute bits of staged tool files with the ``copy``, ``transfer``
  and remote staging actions, so tools that run a helper script from
  ``$__tool_directory__`` under ``rewrite_parameters`` no longer fail with
  "Permission denied". `Pull Request 588`_
* Retry collecting a ``copy`` or ``hardlink`` output whose source is missing,
  refreshing its directory before each retry, so outputs that another NFS
  client just wrote are no longer collected as empty datasets. The new
  ``output_collection_retries`` destination parameter sets the number of
  retries (default ``3``, ``0`` disables them). `Pull Request 589`_
* Document which path types to hardlink: only inputs, never ``metadata``,
  ``workdir``, ``jobdir`` or outputs, and not as ``default_file_action``.
  `Pull Request 587`_


---------------------
0.16.2 (2026-11-20)
---------------------
* Add ``hardlink`` and ``remote_hardlink`` file actions to stage inputs and
  outputs through hardlinks on the Galaxy or Pulsar side (also in 0.15.17).
  Source and destination must be on the same filesystem; link errors are
  reported without falling back to copying, and changes to either path affect
  the shared file. `Pull Request 584`_, `Pull Request 586`_


---------------------
0.15.17 (2026-11-20)
---------------------
* Add ``hardlink`` and ``remote_hardlink`` file actions to stage inputs and
  outputs through hardlinks on the Galaxy or Pulsar side. Source and
  destination must be on the same filesystem; link errors are reported without
  falling back to copying, and changes to either path affect the shared file.
  `Pull Request 584`_
* Fix the AMQP ack manager thread crashing on its first wake-up since 0.15.16,
  which stopped unacknowledged messages from being republished (thanks to
  `@natefoo`_). `Pull Request 556`_
* Retry connection-level curl failures during staging again (e.g. a download
  truncated by a proxy, transport code 92) instead of failing the job on the
  first attempt, a regression in 0.15.16 (thanks to `@natefoo`_).
  `Pull Request 565`_
* CI: run the Galaxy framework tests on Python 3.11 and install slurm-drmaa
  from pinned Launchpad debs. `Pull Request 585`_


---------------------
0.16.1 (2026-11-20)
---------------------
* Add ``preprocess_max_concurrent`` and ``postprocess_max_concurrent`` manager
  options to cap how many jobs transfer inputs or outputs at once.
  `Pull Request 569`_
* Stop staging and launching jobs killed before launch, whichever manager runs
  them, and report them as cancelled. `Pull Request 569`_
* Report why a job failed to Galaxy with a ``runner_state`` in the final status
  so job resubmission conditions such as ``memory_limit_reached`` work for
  Pulsar destinations. Add a ``queued_slurm`` manager that determines this for
  Slurm jobs; ``queued_cli`` reports it for LSF and Slurm, and the polling Kubernetes
  client for out of memory and deadline failures. `Issue 492`_,
  `Pull Request 570`_
* Report node failures, preemption and jobs cancelled outside of Galaxy as their
  own ``runner_state`` values, and add a ``runner_state_message`` with details for
  the user. `Issue 492`_, `Pull Request 570`_
* Start a job resubmitted by Galaxy over a message queue from a clean job
  directory instead of ignoring it as a redelivered setup message. `Issue 492`_,
  `Pull Request 570`_
* Record preprocess and postprocess file transfer time, count, and bytes for
  Galaxy's ``pulsar`` job metrics plugin. `Pull Request 518`_
* Skip unavailable job metrics plugins in Pulsar's shared configuration. `Pull Request 518`_
* Fix the Ruff 0.17 datetime import-alias lint failures. `Pull Request 546`_
* Send all chunks of a ``remote_transfer_tus`` stage-out over one connection
  instead of a new TCP and TLS connection per chunk, using a built-in tus
  client; ``tuspy`` is no longer required. Retry a failed chunk from the
  server's offset (``PULSAR_TUS_RETRIES``, ``PULSAR_TUS_RETRY_DELAY``) and time
  out stalled requests (``PULSAR_TUS_TIMEOUT``). A failed TUS upload of a
  working-directory output now fails the job instead of only logging a
  warning. Builds on retries added to the ``tuspy`` uploader (thanks to
  `@natefoo`_). `Pull Request 548`_, `Pull Request 549`_
* Add a ``remote_pulsar_version`` destination parameter to declare the remote
  Pulsar's version for ``jobs_directory`` destinations, which never contact
  Pulsar to learn it. The version of published ``galaxy/pulsar-pod-staging``
  images is known without it. Job configs now record where ``pulsar_version``
  came from, so Galaxy no longer mistakes the client library's version for the
  remote's. `Issue 135`_, `Pull Request 523`_
* Keep Google Cloud Batch job names stable across Pulsar clients and record the
  launched name as the job's external id, so Galaxy polls and stops the right
  job after a resubmission. Add ``job_id_prefix`` (validated against GCP's job
  name rules) and ``gcp_kill_action: delete|cancel`` destination parameters.
  `Pull Request 473`_
* Make the job script's backup of ``working/``, ``outputs/`` and ``configs/``
  atomic, so a job killed mid-copy no longer leaves a truncated ``<dir>.orig``
  that a rerun (resubmission or Slurm requeue) would restore over the intact
  directory. `Pull Request 567`_
* Report ``failed`` to clients polling for status (REST and embedded runners)
  when postprocessing could not stage a job's outputs, instead of
  ``complete`` (thanks to `@nuwang`_). `Pull Request 552`_
* Fix the AMQP ack manager thread crashing on its first wake-up since 0.15.16,
  which stopped unacknowledged messages from being republished (thanks to
  `@natefoo`_). `Pull Request 556`_
* Retry connection-level curl failures during staging again (e.g. a download
  truncated by a proxy, transport code 92) instead of failing the job on the
  first attempt, a regression in 0.15.16 (thanks to `@natefoo`_).
  `Pull Request 565`_
* Import kombu and amqp names from their defining modules, fixing type checking
  against kombu 5.7. `Pull Request 568`_
* CI: create tox's staging path before the test umask applies, run the Galaxy
  framework tests on Python 3.11, and install slurm-drmaa from pinned
  Launchpad debs. `Pull Request 557`_, `Pull Request 585`_



---------------------
0.16.0 (2026-10-11)
---------------------

* Keep client and staging package initializers lightweight, and separate
  Google Cloud Batch, Kubernetes, and TES clients and configuration into
  backend modules. ``COMMAND_VERSION_FILENAME`` remains in
  ``pulsar.client.staging`` and can be imported without client dependencies.
  Import client and staging APIs from their implementation modules; the
  package-level re-exports are removed. Use
  ``pulsar.client.coexecution_manager.build_client_manager`` for a factory
  supporting both ordinary clients and container coexecution. Staging
  objects pickled with the old package-level paths are no longer supported.
  `Pull Request 537`_


---------------------
0.15.16 (2026-10-08)
---------------------

* Send tool stdout and stderr to Galaxy while the job is running, enabled with
  ``send_stdout_update`` and tuned with ``stdout_update_interval``,
  ``stdout_update_timeout`` and ``stdout_update_chunk_size`` (thanks to
  `@gecage952`_). `Pull Request 503`_
* Recover jobs that were postprocessing when Pulsar restarted instead of losing
  them. `Issue 354`_, `Issue 393`_, `Pull Request 519`_
* Support configuring the AMQP heartbeat interval with ``amqp_heartbeat``, or
  disabling heartbeats with ``false`` or ``0`` (thanks to `@natefoo`_).
  `Pull Request 502`_
* Allow a ``user_mapping_script`` for the ``queued_external_drmaa`` manager,
  mapping the client-supplied user name to a local user when submitting as the
  real user (thanks to `@bernt-matthias`_). `Pull Request 451`_
* Add native ``cvmfsexec`` support to Pulsar managers (``mountrepo`` and
  ``namespace`` modes), configured via a ``cvmfsexec`` manager option or a
  per-job override, for accessing CVMFS repositories (and CVMFS-hosted
  container images) on hosts without a system-wide ``/cvmfs`` (thanks to
  `@natefoo`_). `Pull Request 475`_
* Add a dedicated ``container`` file-action path type for rewriting resolved
  container image paths (e.g. a Singularity/Apptainer image on CVMFS) via a
  ``rewrite`` action, without overloading the ``unstructured`` tool-parameter
  path type. **Note:** ``path_types: "*any*"`` now also matches container image
  paths. `Pull Request 475`_
* Size GCP Batch jobs from the requested ``cores`` and ``mem``, selecting a
  machine type when ``machine_type`` is not configured (thanks to
  `@ksuderman`_). `Pull Request 493`_
* Support a custom GCP Batch VM boot disk image (``custom_vm_image``) and size
  (``boot_disk_size_gb``) (thanks to `@ksuderman`_). `Pull Request 472`_
* Report DRM-side job failures as ``failed`` instead of ``complete`` (thanks to
  `@gkr0110`_), and make ``failed`` terminal in ``StatefulManagerProxy`` so such
  jobs are deactivated, staged back, and reported to the client.
  `Pull Request 485`_
* Fail the job instead of reporting success with missing outputs when an
  infrastructure error (disk full, I/O error, transport error) blocks output
  collection or working directory stage out (thanks to `@ksuderman`_).
  `Pull Request 467`_, `Pull Request 505`_
* Fix a job recovery startup race where the monitor could poll recovered jobs
  before their external IDs were restored, without losing the ``lost`` status
  notification when recovery fails (thanks to `@mvdbeek`_). `Pull Request 496`_
* Follow redirects in the curl transport, restart downloads the server cannot
  resume, and keep TUS uploads when Pulsar rebuilds a ``remote_transfer_tus``
  action. **Note:** ``remote_transfer_tus`` now really uses TUS, so servers
  without ``tuspy`` fail stage out instead of silently falling back to a POST
  (thanks to `@nuwang`_). `Pull Request 526`_
* Send ``MessageJobClient.get_status()`` requests to the ``status`` queue
  instead of ``setup``, and publish ``failed`` statuses when setup fails before
  the job directory is readable. `Pull Request 532`_
* Cap tool stdout and stderr in status responses at 64 KiB, so a large
  ``maximum_stream_size`` cannot produce an oversized completion message
  (thanks to `@mvdbeek`_). `Pull Request 499`_
* Keep the end of tool and job stdout/stderr when trimming them to
  ``maximum_stream_size`` and to the 64 KiB completion-status limit, instead of
  only the start. The end is usually where a failing tool explains why.
  Document ``maximum_stream_size`` in ``app.yml.sample``. `Issue 158`_,
  `Pull Request 524`_
* Use the task ID recorded by TES for polling and cancellation instead of the
  Galaxy job ID. `Pull Request 491`_
* Close leaked file, pycurl and requests handles (thanks to `@mvdbeek`_).
  `Pull Request 500`_
* Report malformed ``env`` entries in job destinations clearly instead of
  crashing while building environment statements (thanks to `@natefoo`_).
  `Pull Request 504`_
* ``pulsar-chown-working-directory`` runs ``chown`` without a shell and exits
  non-zero when it fails. Previously a failed ``chown`` went unnoticed by the
  ``queued_external_drmaa`` manager, which checks the script's exit status.
* Honor daemon-control arguments in ``--mode webless``, preserve daemon logs
  in ``pulsar.log``, and add a ``daemon`` installation extra (thanks to
  `@gkr0110`_). `Pull Request 494`_
* Remove the ``__PULSAR_JOBS_DIRECTORY__`` destination token, which never
  worked. Substitution only ever reached the job's command line, so staged
  config files, metadata and tool scripts kept the literal token. The command
  line was broken too: Galaxy re-derives the job and tool directories from the
  working directory with ``os.path.abspath``, which on a relative token path
  splices in Galaxy's own working directory, so a single command mixed a
  correct ``/staging/<id>/working`` with a ``/galaxy/cwd//staging/<id>``
  job directory and tool_files path. ``tool_script.sh`` lives in the job
  directory, so little could run. Set ``jobs_directory`` to the staging path
  configured on the Pulsar side instead. The per-job
  ``__PULSAR_JOB_DIRECTORY__`` token used by ``rewrite`` file actions is
  unaffected. `Pull Request 515`_
* Remove the experimental Apache Mesos framework and executor. Apache Mesos has
  been retired to the Apache Attic, the ``mesos.native`` bindings the code
  imported were only ever distributed with a Mesos build, and nothing here has
  had a functional change since 2015. `Pull Request 511`_
* Bind Pulsar to the manager name Galaxy returns from compute-resource
  registration rather than to the relay ``sub`` claim. ``pulsar-config
  register-with-galaxy`` wrote the wrong name into ``app.yml``, so registration
  reported success while jobs stayed queued (thanks to `@dSizovs`_).
  `Pull Request 514`_
* Require that manager name: ``register-with-galaxy`` no longer falls back to
  the relay ``sub`` and no longer proposes a name in the registration payload
  (Galaxy mints its own and ignores ours). A registration response without a
  manager name now fails loudly instead of writing an ``app.yml`` bound to a
  guessed name (thanks to `@mvdbeek`_). `Pull Request 516`_
* Document Galaxy and Pulsar compatibility per modality (REST, message queue,
  relay, coexecution) in a new ``Galaxy Compatibility`` docs page generated
  from ``docs/compatibility.yml``. `Pull Request 536`_
* Document the release-branch process (``master`` carries the next minor,
  ``release_0.N`` its point releases) and replace the old release targets with
  ``make release-check``, ``make release``, ``make release-branch``, and
  ``make push-release``. Backfill this section with every PR merged since
  0.15.15. `Pull Request 540`_, `Pull Request 543`_
* Document ``min_polling_interval`` in ``app.yml.sample`` (thanks to
  `@martenson`_). `Pull Request 379`_
* Documentation fixes for running jobs as the real user, AMQP queue
  durability, and typos and grammar (thanks to `@bernt-matthias`_,
  `@mvdbeek`_, and `@martincarrere`_). `Pull Request 424`_,
  `Pull Request 474`_, `Pull Request 495`_, `Pull Request 497`_
* Add type annotations to the job managers (thanks to `@bernt-matthias`_).
  `Pull Request 427`_
* Replace flake8 with ruff, check import order with isort in CI, and type check
  with Pyrefly alongside mypy (``tox -e pyrefly``), pinning both checkers in
  ``dev-requirements.txt``. `Pull Request 489`_, `Pull Request 507`_,
  `Pull Request 539`_
* Harden GitHub workflows following zizmor recommendations and move CI to
  ``ubuntu-24.04`` (thanks to `@nsoranzo`_). `Pull Request 478`_,
  `Pull Request 506`_, `Pull Request 508`_
* Fix the resilience harness readiness checks, move it into ``pulsar.testing``,
  and make the persistence and WSGI tests poll instead of sleeping (thanks to
  `@nuwang`_). `Pull Request 487`_, `Pull Request 488`_, `Pull Request 509`_,
  `Pull Request 525`_, `Pull Request 528`_, `Pull Request 531`_,
  `Pull Request 534`_

---------------------
0.15.15 (2026-07-13)
---------------------
* Bump up minimum Python versions for tests (thanks to `@mvdbeek`_). `Pull
  Request 437`_
* Drop use of ``distutils``, ``pkg_resources``, and ``stopit`` (thanks to
  `@nsoranzo`_). `Pull Request 438`_
* Paste to Gunicorn (thanks to `@mvdbeek`_). `Pull Request 440`_
* Fail fast on permanent HTTP errors during staging (thanks to `@mvdbeek`_).
  `Pull Request 444`_
* Add Python 3.12, 3.13, and 3.14 support (thanks to `@mvdbeek`_). `Pull
  Request 446`_
* Force-copy input metadata files when ``default_file_action`` is ``none``
  (thanks to `@mvdbeek`_). `Pull Request 449`_
* Harden Pulsar's job lifecycle against restart, broker, and Galaxy outages
  (thanks to `@mvdbeek`_). `Pull Request 448`_
* Make sudo calls return stdout as ``str`` (thanks to `@bernt-matthias`_).
  `Pull Request 450`_
* Drop poster, default to requests-based transport (thanks to `@natefoo`_).
  `Pull Request 453`_
* Pin the Bookworm Docker image and restrict the wheel glob to Python 3
  (thanks to `@martincarrere`_). `Pull Request 455`_
* Use ``sphinx_rtd_theme`` for documentation (thanks to `@natefoo`_). `Pull
  Request 456`_
* Update Galaxy job configuration documentation to use YAML syntax (thanks to
  `@natefoo`_). `Pull Request 457`_
* Bootstrap pulsar-relay credentials through the OIDC device flow (thanks to
  `@mvdbeek`_). `Pull Request 454`_
* Publish capability snapshots to the relay for Galaxy BYOC (thanks to
  `@mvdbeek`_). `Pull Request 458`_
* Sync Galaxy BYOC bootstrap URLs with the ``compute_resources`` rename
  (thanks to `@mvdbeek`_). `Pull Request 459`_
* Block on Kombu producer-pool acquisition rather than raising
  ``LimitExceeded`` (thanks to `@mvdbeek`_). `Pull Request 461`_
* Fix pytest 9.1 duplicate parametrization error (thanks to `@ksuderman`_).
  `Pull Request 464`_
* Fix queued_cli Slurm completion detection (thanks to `@dSizovs`_). `Pull
  Request 460`_
* Fix documentation typos (thanks to `@jeis4wpi`_). `Pull Request 462`_
* Fix GCP Batch co-execution deadlocks (thanks to `@ksuderman`_). `Pull
  Request 466`_
* Drain relay poll waiters on stop or kill (thanks to `@ksuderman`_). `Pull
  Request 470`_

---------------------
0.15.14 (2025-01-20)
---------------------
* Fix install_wheel test by switching to docker and disabling
  ``outputs_to_working_directory`` (thanks to `@mvdbeek`_). `Pull Request 436`_
* Add no-op BaseAction.write_from_path for actions that don't need staging
  (thanks to `@mvdbeek`_). `Pull Request 435`_

---------------------
0.15.13 (2026-01-12)
---------------------
* Restrict collection of dynamic working dir output to specified directory
  (thanks to `@mvdbeek`_). `Pull Request 432`_
* Documentation fixes (thanks to `@nsoranzo`_). `Pull Request 433`_
* Implement pulsar-relay retry handling, improve message resume (thanks to
  `@mvdbeek`_). `Pull Request 421`_
* Better cleanup after external DRMAA and condor jobs (thanks to `@bernt-matthias`_).
  `Pull Request 429`_

---------------------
0.15.12 (2025-11-28)
---------------------

* Avoid pastescript for config file parsing (thanks to `@mvdbeek`_). `Pull Request 426`_
* Fix relay docs (thanks to `@mvdbeek`_). `Pull Request 420`_
* Add pulsar relay mode (thanks to `@mvdbeek`_). `Pull Request 419`_
* CI improvements and type annotations (thanks to `@nsoranzo`_). `Pull Request 418`_

---------------------
0.15.11 (2025-09-30)
---------------------

* Support collecting dirs via ``from_work_dir`` (thanks to `@mvdbeek`_). `Pull Request 410`_
* Enable dependabot version updates for GitHub actions (thanks to
  `@nsoranzo`_). `Pull Request 411`_
* Update release information docs. `Pull Request 409`_

---------------------
0.15.10 (2025-09-04)
---------------------

* Implement GCP Batch co-execution job runner.
  `Pull Request 404`_
* Customizable Pulsar test file server port and files endpoint
  (thanks to `@kysrpex`_). `Pull Request 406`_

---------------------
0.15.9 (2025-07-17)
---------------------
* Support HTCondor in CLUSTER_SLOTS_STATEMENT.sh (thanks to `@kysrpex`_).
  `Pull Request 405`_
* BasicAuth for PulsarTesRunner (thanks to `@BorisYourich`_). `Pull Request
  391`_
* Move `get_pulsar_app_config()` and `_ensure_manager_config()`  (thanks to
  `@jmchilton`_). `Pull Request 402`_

---------------------
0.15.8 (2025-06-09)
---------------------
* Add a deploy CI workflow (thanks to `@nsoranzo`_). `Pull Request 387`_
* Fix staging location of legacy tool files (thanks to `@mvdbeek`_). `Pull
  Request 398`_
* Add procps so we can inspect running processes from within pulsar (thanks to
  `@nuwang`_). `Pull Request 397`_
* Share docker group between pulsar and dind (thanks to `@nuwang`_). `Pull
  Request 396`_
* Add dind and apptainer support (thanks to `@nuwang`_). `Pull Request 395`_
* Docker image for kubernetes helm chart (thanks to `@nuwang`_). `Pull Request
  378`_

---------------------
0.15.7 (2025-03-13)
---------------------
* Fix transfer of remote directories (thanks to `@mvdbeek`_). `Pull Request 385`_
* Add health check endpoint (thanks to `@nuwang`_). `Pull Request 382`_
* Prepare dirs from Galaxy, to properly recover resubmitted jobs (thanks to
  `@natefoo`_). `Pull Request 380`_
* Replace obsolete package types-pkg-resources with types-setuptools (thanks
  to `@nuwang`_). `Pull Request 383`_
* Drop nose (thanks to `@neoformit`_). `Pull Request 333`_
* Open tool file contents in `rb` (thanks to `@mvdbeek`_). `Pull Request 372`_
* Do not attempt to complete pre- or post-process if jobs are cancelled in the
  middle of either stage (thanks to `@natefoo`_). `Pull Request 365`_
* Update job_managers.rst (thanks to `@peterg1t`_). `Pull Request 360`_
* Send accept-encoding: identity to get correct content-length on head …
  (thanks to `@mvdbeek`_). `Pull Request 361`_

---------------------
0.15.6 (2024-01-15)
---------------------
* Allow tus uploads to Galaxy.
  `Pull Request 351`_

---------------------
0.15.5 (2023-09-15)
---------------------
* Add catchall OSError to recoverable exceptions (thanks to `@mvdbeek`_).
  `Pull Request 338`_

---------------------
0.15.4 (2023-08-29)
---------------------
* Add .readthedocs.yaml (thanks to `@natefoo`_). `Pull Request 332`_
* Add explicit TimeoutError catching (thanks to `@mvdbeek`_). `Pull Request 337`_
* Update galaxy-job-metrics requirement (thanks to `@cat-bro`_). `Pull Request 334`_

---------------------
0.15.3 (2023-07-20)
---------------------
* Fix Pulsar consumer state after ``ConnectionResetError``. `Pull Request 331`_
* User auth plugins (thanks to `@SergeyYakubov`_). `Pull Request 321`_

---------------------
0.15.2 (2023-05-02)
---------------------
* Fix Pulsar and Pulsar client reconnection to AMQP server. `Pull Request 324`_
* Reduce verbosity of timeout exception catching. `Pull Request 325`_

---------------------
0.15.1 (2023-04-13)
---------------------
* No changes, working around pypi isssue.

---------------------
0.15.0 (2023-04-13)
---------------------

* Updated Galaxy+Pulsar container. `Pull Request 306`_
* Rework container execution - generalize Kubernetes execution to allow it to work without a
  message queue and to allow TES execution based on pydantic-tes (https://github.com/jmchilton/pydantic-tes). `Pull Request 302`_
* Add documentation and diagrams for container execution scenarios. `Pull Request 302`_
* Rework integration tests to use pytest more aggressively.
* Fixes to CI to run more tests that weren't being executed because Tox was not sending
  environment variables through to pytest.
* Add option ``amqp_key_prefix`` to direct task queue naming while retaining simple
  default manager names and such in container scheduling deployments. `Pull Request 315`_
* Various typing and CI fixes. `Pull Request 312`_, `Pull Request 319`_
* Fixes for extra_file handling. `Pull Request 318`_
* Separate tool_stdio and job_stdio handling. `Pull Request 318`_
* Re-import MEMORY_STATEMENT.sh from Galaxy. `Pull Request 297`_
* Add support for logging to sentry. `Pull Request 322`_

---------------------
0.14.16 (2022-10-04)
---------------------

* Fix small regression related to building URLs for client action mapping.

---------------------
0.14.15 (2022-10-03)
---------------------

* Fix small regressions bugs in 0.14.14 - updating runner util code was bigger swap over
  than it seemed.

---------------------
0.14.14 (2022-10-30)
---------------------

* Bring in updated Galaxy runner util code. `Pull Request 303`_
* Fix recovering "lost" jobs where the job directory does not exist at
  startup/recovery time (thanks to `@natefoo`_). `Pull Request 301`_
* Use urlencode to encode path (thanks to `@mvdbeek`_). `Pull Request 299`_
* Support the k8s_job_ttl_secs_after_finished option as in the Galaxy
  Kubernetes runner (thanks to `@natefoo`_). `Pull Request 287`_

---------------------
0.14.13 (2021-12-06)
---------------------

* Don't pass all environment variables to jobs launched by `Manager` (thanks
  to `@nsoranzo`_).
  `Pull Request 295`_
* Drop legacy job conf for Galaxy framework tests, test against
  ``metadata_strategy: extended`` (thanks to `@mvdbeek`_).
  `Pull Request 294`_

---------------------
0.14.12 (2021-11-10)
---------------------

* Fixes to bring HOME and temp directory handling closer to Galaxy native runners.
* Enable globbed from_work_dir outputs for remote metadata.

---------------------
0.14.11 (2021-07-19)
---------------------

* Fix and test for returncode handling in certain cases. `Pull Request 274`_
* Modernize tox. `Pull Request 271`_

---------------------
0.14.10 (2021-07-17)
---------------------

* Don't error out if annotated galaxy.json is absent. `Pull Request 270`_

---------------------
0.14.9 (2021-07-16)
---------------------

* Implement dynamic file sources abstraction for parsing files to transfer
  from ``galaxy.json`` files. `Pull Request 269`_
* Use tool classes to only test remote Galaxy tools. `Pull Request 266`_
* Run Galaxy framework tests against dev and master branches of Galaxy (thanks
  to `@mvdbeek`_). `Pull Request 264`_

---------------------
0.14.8 (2021-07-14)
---------------------

* Fix Galaxy composite input references. `Pull Request 262`_
* Run galaxy's tool framework tests against this repo's pulsar (thanks to
  `@mvdbeek`_). `Pull Request 259`_
    
---------------------
0.14.7 (2021-07-13)
---------------------

* Accept description of tool files to transfer from Galaxy.
  `Pull Request 261`_
* Support globs in from_work_dir outputs (thanks to `@natefoo`_).
  `Pull Request 257`_
* Fix loading the Galaxy dependency resolvers config, plus additional config
  directory fixes (thanks to `@natefoo`_). `Pull Request 256`_

---------------------
0.14.6 (2021-05-24)
---------------------

* Fix for newer Galaxy tool profiles having isolated home directories.

---------------------
0.14.5 (2021-04-15)
---------------------

* Potential fix for setting file actions via job destination parameters.

---------------------
0.14.4 (2021-04-14)
---------------------

* Re-attempt release process - published wrong branch with 0.14.3.

---------------------
0.14.3 (2021-04-13)
---------------------

* Allow transferring fewer files from Pulsar when using extended metadata with
  Galaxy.

---------------------
0.14.2 (2021-02-15)
---------------------

* Fix the use of requests, limits, and walltime with coexecution pods. `Pull Request 246`_

---------------------
0.14.1 (2021-02-02)
---------------------

* Fix the use of named managers with coexecution pods. `Pull Request 242`_

---------------------
0.14.0 (2020-09-17)
---------------------

* fix the PyYAML "load() deprecation" warning (thanks to `@gmauro`_). `Pull
  Request 232`_
* Set the DRMAA workingDirectory to the job's working directory
  `Pull Request 230`_
* Fix a unicode issue and polish a bit of variables (thanks to `@gmauro`_).
  `Pull Request 229`_
* Respond to MQ messages requesting status updates. `Pull Request 228`_
* Fix REST connections broken with Py3 using standard transport `Issue 227`_
  `Pull Request 231`_
* Drop Python 2.7 support in standard transport, drop Python 2.7 tests and fix
  Python 3.7 wheel install test, general test debugging enhancements.
  `Pull Request 231`_
* drop python 2.6 and add 3.7 and update the testing infrastructure to a more
  recent Ubuntu setup (thanks to `@bgruening`_). `Pull Request 226`_
* Use is_alive in favour of isAlive for Python 3.9 compatibility (thanks to
  `@tirkarthi`_). `Issue 224`_ `Pull Request 225`_
* Request and register ports for Galaxy ITs when using Kubernetes.
  `Pull Request 223`_
* Implement killing k8s jobs. `Pull Request 221`_
* Respond to MQ messages requesting status updates.
  `Pull Request 228`_
* Drop python 2.6 and add 3.7 and update the testing infrastructure to a more
  recent Ubuntu setup (thanks to `@bgruening`_). `Pull Request 226`_
* Add a more descriptive message in case of error parsing an external id
  (thanks to `@gmauro`_). `Pull Request 213`_
* Use requests (thanks to `@mvdbeek`_). `Pull Request 216`_
* Use is_alive in favour of isAlive for Python 3.9 compatibility (thanks to
  `@tirkarthi`_). `Pull Request 225`_
* Debug connection string for AMQP.
  `Pull Request 217`_
* Various small Kubernetes fixes and enhancements.
  `Pull Request 218`_, `Pull Request 219`_
* Improvements and fixes to container handling.
  `Pull Request 202`_
* Fix a typo in exception logging thanks to @erasche.
  `Pull Request 203`_
* Cleanup config file handling a bit by removing branch for very
  old Pulsar servers likely no longer supported.
  `Pull Request 201`_

---------------------
0.13.1 (2020-09-16)
---------------------

* Pinned all listed requirements. This is the final version of Pulsar to support Python 2.

---------------------
0.13.0 (2019-06-25)
---------------------

* Various improvements and simplifications to Kubernetes job execution.

---------------------
0.12.1 (2019-06-03)
---------------------

* Retry botched release that didn't include all relevant commits.

---------------------
0.12.0 (2019-06-03)
---------------------

* Revise Python Galaxy dependencies to use newer style Galaxy decomposition.
  galaxy-lib can no longer be installed in Pulsar's environment, so you will
  likely need to rebuild your Pulsar virtualenv for this release.
  `Pull Request 187`_
* Add a ``Dockerfile`` for Pulsar with CVMFS (thanks to `@nuwang`_ and `@afgane`_).
  `Pull Request 166`_
* Various small improvements to Kubernetes pod execution environment.
  `Pull Request 190`_
* Improve readme linting.
  `Pull Request 186`_
* Update example docs for Condor (thanks to `@bgruening`_).
  `Pull Request 189`_

---------------------
0.11.0 (2019-05-16)
---------------------

* Implement staging Galaxy metadata input files in the client.
  39de377_
* Fix 'amqp_ack_republish_time' in sample (thanks to `@dannon`_).
  `Pull Request 185`_
* Updated amqp_url in job_conf_sample_mq_rsync.xml (thanks to `@AndreasSko`_).
  `Pull Request 184`_
* Use wildcard char for pulsar version (thanks to `@VJalili`_).
  `Pull Request 181`_
* Refactor toward more structured inputs. f477bc4_
* Refactor toward passing objectstore identifying information around.
  `Pull Request 180`_
* Rework imports for new Galaxy library structure. da086c9_
* Revert empty input testing, it really probably should cause a failure
  to transfer a non-existent file.
  8bd5511_
* Better client mapper documentation. b6278b4_

---------------------
0.10.0 (2019-05-06)
---------------------

* Implement support for Kubernetes two container pod jobs - staging and
  tool execution as separate containers in the same job's pod.
  `Pull Request 176`_, `Pull Request 178`_

---------------------
0.9.1 (2019-05-01)
---------------------

* Fix duplicate inputs being a problem when staging Galaxy files.
  `Pull Request 175`_
* Fix deprecated ``assertEquals()`` (thanks to @nsoranzo). `Pull Request 173`_
* Fix a method missing problem. `Pull Request 174`_
* Sync "recent" galaxy runner util changes. `Pull Request 177`_

---------------------
0.9.0 (2019-04-12)
---------------------
    
* Add configuration parameter to limit stream size read from disk. `Pull
  Request 157`_
* Pass full job status for failed and lost jobs. `Pull Request 159`_
* Improve message handling if problems occur during job setup/staging. `Pull
  Request 160`_
* Rework preprocessing job state to improve restartability and reduce job loss.
  **This change should be applied while no jobs are running.**
  `Pull Request 164`_
* Add support for overriding config through environment variables (thanks to
  @nuwang). `Pull Request 165`_
* Minor docs updates (thanks to @afgane). `Pull Request 170`_
* Python 3 fixes in Pulsar client (thanks to `@mvdbeek`_). `Pull Request 172`_

---------------------
0.8.3 (2018-02-08)
---------------------

* Create universal wheels to enable Python 3 support when installing from PyPI
  (thanks to @nsoranzo).
  `Pull Request 156`_

---------------------
0.8.1 (2018-02-08)
---------------------

* Update link for logo image. `Pull Request 145`_
* Minor error and log message typos (thanks to @blankenberg).
  `Pull Request 146`_, `Pull Request 153`_
* Fixes/improvements for catching quoted tool files. `Pull Request 148`_
* Fix config sample parsing so run.sh works out of the box.
  `Pull Request 149`_

---------------------
0.8.0 (2017-09-21)
---------------------

* Support new features in Galaxy job running/scripting so that Pulsar respects
  ``$GALAXY_VIRTUAL_ENV`` and ``$PRESERVE_GALAXY_ENVIRONMENT``. Fix remote
  metadata in cases where the tool environment changes the ``python`` on
  ``$PATH``. `Pull Request 137`_
* Precreate Galaxy tool outputs on the remote before executing (fixes a bug
  related to missing output files on stage out). `Pull Request 141`_
* Support the remote_transfer file action without setting the
  ``jobs_directory`` destination param `Pull Request 136`_
* Fix invalid character in job managers documentation (thanks to @mapa17).
  `Pull Request 130`_
* Fix ``conda_auto_*`` option resolution and include a sample
  ``dependency_resolvers_conf.xml`` (thanks to @mapa17). `Pull Request 132`_
* Fix tox/Travis tests. `Pull Request 138`_, `Pull Request 139`_,
  `Pull Request 140`_
* Fix a bug with AMQP acknowledgement. `Pull Request 143`_

---------------------
0.7.4 (2017-02-07)
---------------------

* Fix Conda resolution and add a test case. 11ce744_
* Style fixes for updated flake8 libraries. 93ab8a1_, 3573341_
* Remove unused script. 929bffa_
* Fixup README. 629fdea_
    

---------------------
0.7.3 (2016-10-31)
---------------------

* Fix  "AttributeError" when submitting a job as a real user.
  `Pull Request 124`_, `Issue 123`_

---------------------
0.7.2 (2016-08-31)
---------------------

* Fix bug causing loops on in response to preprocessing error conditions.

---------------------
0.7.1 (2016-08-29)
---------------------

* Do a release to circumvent a tool version logic error in Galaxy (
  released Galaxy versions think 0.7.0 < 0.7.0.dev3).

---------------------
0.7.0 (2016-08-26)
---------------------

* Update Makefile to allow release pulsar as an application and a library 
  for Galaxy at the same time.
* Small update to test scripts for TravisCI changes.
* Improvements for embedded Galaxy runner. (TODO: fill this out)
* Remove support for Python 2.6. 60bf962_
* Update docs to describe project goverance and reuse Galaxy's
  Code of Conduct. 7e23d43_, dc47140_
* Updated cluster slots detection for SLURM from Galaxy. cadfc5a_
* Various changes to allow usage within Galaxy as a library. ce9d4f9_
* Various changes to allow embedded Pulsar managers within Galaxy.
  ce9d4f9_, d262323_, 8f7c04a_
* Introduce a separate working and metadata directory as required for
  Galaxy 16.04 that requires this separation. 6f4328e_
* Improve logging and comments. 38953f3_, a985107_, ad33cb9_
* Add Tox target for Python 2.7 unit testing. d7c524e_
* Add ``Makefile`` command for setup.py develop. fd82d00_

---------------------
0.6.1 (2015-12-23)
---------------------

* Tweak release process that left 0.6.0 with an incorrect PyPI description page.

---------------------
0.6.0 (2015-12-23)
---------------------

* Pulsar now depends on the new ``galaxy-lib`` Python package instead of
  manually synchronizing Python files across Pulsar and Galaxy.
* Numerous build and testing improvements.
* Fixed a documentation bug in the code (thanks to @erasche). e8814ae_
* Remove galaxy.eggs stuff from Pulsar client (thanks to @natefoo). 00197f2_
* Add new logo to README (thanks to @martenson). abbba40_
* Implement an optional awknowledgement system on top of the message queue
  system (thanks to @natefoo). `Pull Request 82`_ 431088c_
* Documentation fixes thanks to @remimarenco. `Pull Request 78`_, `Pull Request 80`_
* Fix project script bug introduced this cycle (thanks to @nsoranzo). 140a069_
* Fix config.py on Windows (thanks to @ssorgatem). `Pull Request 84`_
* Add a job manager for XSEDE jobs (thanks to @natefoo). 1017bc5_
* Fix pip dependency installation (thanks to @afgane) `Pull Request 73`_

------------------------
0.5.0 (2015-05-08)
------------------------

* Allow cURL downloader to resume transfers during staging in (thanks to
  @natefoo). 0c61bd9_
* Fix to cURL downloaders status code handling (thanks to @natefoo). 86f95ce_
* Fix non-wheel installs from PyPI. `Issue 72`_
* Fix mesos imports for newer versions of mesos (thanks to @kellrott). fe3e919_
* More, better logging. 2b3942d_, fa2b6dc_

------------------------
0.4.0 (2015-04-20)
------------------------

* Python 3 support. `Pull Request 62`_
* Fix bug encountered when running ``pulsar-main`` and ``pulsar-config`` commands as scripts. 9d43ae0_
* Add ``pulsar-run`` script for issues commands against a Pulsar server (experimental). 3cc7f74_

------------------------
0.3.0 (2015-04-12)
------------------------

* Changed the name of project to Pulsar, moved to Github.
* New RESTful web services interface.
* SCP and Rsync file staging options added by E. Rasche. `Pull 
  Request <https://github.com/galaxyproject/pulsar/pull/34>`__
* Allow YAML based configuration.
* Support for more traditional ``pip``/``setup.py``-style
  installs.
* Dozens of smaller bugfixes and documentation updates.

---------------------
0.2.0
---------------------

* Last version named the LWR - found on `BitBucket <https://bitbucket.org/jmchilton/lwr>`__.
* Still supported in Galaxy as of 15.03 the release.
* Introduced support for submitting to various queueing systems,
  operation as a Mesos framework, Docker support, and
  various other advanced deployment options.
* Message queue support.
* Framework for configurable file actions introduced.

---------------------
0.1.0
---------------------

* Simple support for running jobs managed by the Python LWR
  web process.
* https://bitbucket.org/jmchilton/lwr/branch/0.1

---------------------
0.0.1
---------------------

* See the original `announcement <http://dev.list.galaxyproject.org/New-Remote-Job-Runner-td4138951.html>`__
  and `initial commit <https://github.com/galaxyproject/pulsar/commit/163ed48d5a1902ceb84c38f10db8cbe5a0c1039d>`__.


.. github_links
.. _Pull Request 563: https://github.com/galaxyproject/pulsar/pull/563
.. _Pull Request 602: https://github.com/galaxyproject/pulsar/pull/602
.. _Pull Request 560: https://github.com/galaxyproject/pulsar/pull/560
.. _Pull Request 572: https://github.com/galaxyproject/pulsar/pull/572
.. _Pull Request 601: https://github.com/galaxyproject/pulsar/pull/601
.. _Pull Request 603: https://github.com/galaxyproject/pulsar/pull/603
.. _Pull Request 604: https://github.com/galaxyproject/pulsar/pull/604
.. _Pull Request 600: https://github.com/galaxyproject/pulsar/pull/600
.. _Pull Request 599: https://github.com/galaxyproject/pulsar/pull/599
.. _Pull Request 598: https://github.com/galaxyproject/pulsar/pull/598
.. _Pull Request 564: https://github.com/galaxyproject/pulsar/pull/564
.. _Pull Request 596: https://github.com/galaxyproject/pulsar/pull/596
.. _Pull Request 595: https://github.com/galaxyproject/pulsar/pull/595
.. _Pull Request 594: https://github.com/galaxyproject/pulsar/pull/594
.. _Pull Request 593: https://github.com/galaxyproject/pulsar/pull/593
.. _Pull Request 592: https://github.com/galaxyproject/pulsar/pull/592
.. _Pull Request 591: https://github.com/galaxyproject/pulsar/pull/591
.. _Pull Request 589: https://github.com/galaxyproject/pulsar/pull/589
.. _Pull Request 588: https://github.com/galaxyproject/pulsar/pull/588
.. _Pull Request 587: https://github.com/galaxyproject/pulsar/pull/587
.. _Pull Request 553: https://github.com/galaxyproject/pulsar/pull/553
.. _Pull Request 586: https://github.com/galaxyproject/pulsar/pull/586
.. _Pull Request 584: https://github.com/galaxyproject/pulsar/pull/584
.. _Pull Request 585: https://github.com/galaxyproject/pulsar/pull/585
.. _Pull Request 570: https://github.com/galaxyproject/pulsar/pull/570
.. _Pull Request 568: https://github.com/galaxyproject/pulsar/pull/568
.. _Pull Request 567: https://github.com/galaxyproject/pulsar/pull/567
.. _Pull Request 565: https://github.com/galaxyproject/pulsar/pull/565
.. _Pull Request 557: https://github.com/galaxyproject/pulsar/pull/557
.. _Pull Request 556: https://github.com/galaxyproject/pulsar/pull/556
.. _Pull Request 552: https://github.com/galaxyproject/pulsar/pull/552
.. _Pull Request 548: https://github.com/galaxyproject/pulsar/pull/548
.. _Pull Request 523: https://github.com/galaxyproject/pulsar/pull/523
.. _Pull Request 569: https://github.com/galaxyproject/pulsar/pull/569
.. _Pull Request 549: https://github.com/galaxyproject/pulsar/pull/549
.. _Pull Request 546: https://github.com/galaxyproject/pulsar/pull/546
.. _Pull Request 518: https://github.com/galaxyproject/pulsar/pull/518
.. _Pull Request 473: https://github.com/galaxyproject/pulsar/pull/473
.. _Pull Request 537: https://github.com/galaxyproject/pulsar/pull/537
.. _Pull Request 543: https://github.com/galaxyproject/pulsar/pull/543
.. _Pull Request 540: https://github.com/galaxyproject/pulsar/pull/540
.. _Pull Request 539: https://github.com/galaxyproject/pulsar/pull/539
.. _Pull Request 536: https://github.com/galaxyproject/pulsar/pull/536
.. _Pull Request 534: https://github.com/galaxyproject/pulsar/pull/534
.. _Pull Request 532: https://github.com/galaxyproject/pulsar/pull/532
.. _Pull Request 531: https://github.com/galaxyproject/pulsar/pull/531
.. _Pull Request 528: https://github.com/galaxyproject/pulsar/pull/528
.. _Pull Request 526: https://github.com/galaxyproject/pulsar/pull/526
.. _Pull Request 525: https://github.com/galaxyproject/pulsar/pull/525
.. _Pull Request 524: https://github.com/galaxyproject/pulsar/pull/524
.. _Pull Request 519: https://github.com/galaxyproject/pulsar/pull/519
.. _Pull Request 516: https://github.com/galaxyproject/pulsar/pull/516
.. _Pull Request 515: https://github.com/galaxyproject/pulsar/pull/515
.. _Pull Request 514: https://github.com/galaxyproject/pulsar/pull/514
.. _Pull Request 511: https://github.com/galaxyproject/pulsar/pull/511
.. _Pull Request 509: https://github.com/galaxyproject/pulsar/pull/509
.. _Pull Request 508: https://github.com/galaxyproject/pulsar/pull/508
.. _Pull Request 507: https://github.com/galaxyproject/pulsar/pull/507
.. _Pull Request 506: https://github.com/galaxyproject/pulsar/pull/506
.. _Pull Request 505: https://github.com/galaxyproject/pulsar/pull/505
.. _Pull Request 504: https://github.com/galaxyproject/pulsar/pull/504
.. _Pull Request 503: https://github.com/galaxyproject/pulsar/pull/503
.. _Pull Request 502: https://github.com/galaxyproject/pulsar/pull/502
.. _Pull Request 500: https://github.com/galaxyproject/pulsar/pull/500
.. _Pull Request 499: https://github.com/galaxyproject/pulsar/pull/499
.. _Pull Request 497: https://github.com/galaxyproject/pulsar/pull/497
.. _Pull Request 496: https://github.com/galaxyproject/pulsar/pull/496
.. _Pull Request 495: https://github.com/galaxyproject/pulsar/pull/495
.. _Pull Request 494: https://github.com/galaxyproject/pulsar/pull/494
.. _Pull Request 493: https://github.com/galaxyproject/pulsar/pull/493
.. _Pull Request 491: https://github.com/galaxyproject/pulsar/pull/491
.. _Pull Request 489: https://github.com/galaxyproject/pulsar/pull/489
.. _Pull Request 488: https://github.com/galaxyproject/pulsar/pull/488
.. _Pull Request 487: https://github.com/galaxyproject/pulsar/pull/487
.. _Pull Request 485: https://github.com/galaxyproject/pulsar/pull/485
.. _Pull Request 478: https://github.com/galaxyproject/pulsar/pull/478
.. _Pull Request 475: https://github.com/galaxyproject/pulsar/pull/475
.. _Pull Request 474: https://github.com/galaxyproject/pulsar/pull/474
.. _Pull Request 472: https://github.com/galaxyproject/pulsar/pull/472
.. _Pull Request 467: https://github.com/galaxyproject/pulsar/pull/467
.. _Pull Request 451: https://github.com/galaxyproject/pulsar/pull/451
.. _Pull Request 427: https://github.com/galaxyproject/pulsar/pull/427
.. _Pull Request 424: https://github.com/galaxyproject/pulsar/pull/424
.. _Pull Request 379: https://github.com/galaxyproject/pulsar/pull/379
.. _Issue 492: https://github.com/galaxyproject/pulsar/issues/492
.. _Issue 393: https://github.com/galaxyproject/pulsar/issues/393
.. _Issue 354: https://github.com/galaxyproject/pulsar/issues/354
.. _Issue 158: https://github.com/galaxyproject/pulsar/issues/158
.. _Issue 135: https://github.com/galaxyproject/pulsar/issues/135
.. _Pull Request 470: https://github.com/galaxyproject/pulsar/pull/470
.. _Pull Request 466: https://github.com/galaxyproject/pulsar/pull/466
.. _Pull Request 464: https://github.com/galaxyproject/pulsar/pull/464
.. _Pull Request 462: https://github.com/galaxyproject/pulsar/pull/462
.. _Pull Request 461: https://github.com/galaxyproject/pulsar/pull/461
.. _Pull Request 460: https://github.com/galaxyproject/pulsar/pull/460
.. _Pull Request 459: https://github.com/galaxyproject/pulsar/pull/459
.. _Pull Request 458: https://github.com/galaxyproject/pulsar/pull/458
.. _Pull Request 457: https://github.com/galaxyproject/pulsar/pull/457
.. _Pull Request 456: https://github.com/galaxyproject/pulsar/pull/456
.. _Pull Request 455: https://github.com/galaxyproject/pulsar/pull/455
.. _Pull Request 454: https://github.com/galaxyproject/pulsar/pull/454
.. _Pull Request 453: https://github.com/galaxyproject/pulsar/pull/453
.. _Pull Request 450: https://github.com/galaxyproject/pulsar/pull/450
.. _Pull Request 449: https://github.com/galaxyproject/pulsar/pull/449
.. _Pull Request 448: https://github.com/galaxyproject/pulsar/pull/448
.. _Pull Request 446: https://github.com/galaxyproject/pulsar/pull/446
.. _Pull Request 444: https://github.com/galaxyproject/pulsar/pull/444
.. _Pull Request 440: https://github.com/galaxyproject/pulsar/pull/440
.. _Pull Request 438: https://github.com/galaxyproject/pulsar/pull/438
.. _Pull Request 437: https://github.com/galaxyproject/pulsar/pull/437
.. _Pull Request 436: https://github.com/galaxyproject/pulsar/pull/436
.. _Pull Request 435: https://github.com/galaxyproject/pulsar/pull/435
.. _Pull Request 432: https://github.com/galaxyproject/pulsar/pull/432
.. _Pull Request 433: https://github.com/galaxyproject/pulsar/pull/433
.. _Pull Request 421: https://github.com/galaxyproject/pulsar/pull/421
.. _Pull Request 431: https://github.com/galaxyproject/pulsar/pull/431
.. _Pull Request 430: https://github.com/galaxyproject/pulsar/pull/430
.. _Pull Request 429: https://github.com/galaxyproject/pulsar/pull/429
.. _Pull Request 426: https://github.com/galaxyproject/pulsar/pull/426
.. _Pull Request 420: https://github.com/galaxyproject/pulsar/pull/420
.. _Pull Request 419: https://github.com/galaxyproject/pulsar/pull/419
.. _Pull Request 418: https://github.com/galaxyproject/pulsar/pull/418
.. _Pull Request 411: https://github.com/galaxyproject/pulsar/pull/411
.. _Pull Request 409: https://github.com/galaxyproject/pulsar/pull/409
.. _Pull Request 410: https://github.com/galaxyproject/pulsar/pull/410
.. _Pull Request 404: https://github.com/galaxyproject/pulsar/pull/404
.. _Pull Request 406: https://github.com/galaxyproject/pulsar/pull/406
.. _Pull Request 405: https://github.com/galaxyproject/pulsar/pull/405
.. _Pull Request 391: https://github.com/galaxyproject/pulsar/pull/391
.. _Pull Request 402: https://github.com/galaxyproject/pulsar/pull/402
.. _Pull Request 387: https://github.com/galaxyproject/pulsar/pull/387
.. _Pull Request 398: https://github.com/galaxyproject/pulsar/pull/398
.. _Pull Request 397: https://github.com/galaxyproject/pulsar/pull/397
.. _Pull Request 396: https://github.com/galaxyproject/pulsar/pull/396
.. _Pull Request 395: https://github.com/galaxyproject/pulsar/pull/395
.. _Pull Request 378: https://github.com/galaxyproject/pulsar/pull/378
.. _Pull Request 385: https://github.com/galaxyproject/pulsar/pull/385
.. _Pull Request 382: https://github.com/galaxyproject/pulsar/pull/382
.. _Pull Request 380: https://github.com/galaxyproject/pulsar/pull/380
.. _Pull Request 383: https://github.com/galaxyproject/pulsar/pull/383
.. _Pull Request 333: https://github.com/galaxyproject/pulsar/pull/333
.. _Pull Request 372: https://github.com/galaxyproject/pulsar/pull/372
.. _Pull Request 365: https://github.com/galaxyproject/pulsar/pull/365
.. _Pull Request 360: https://github.com/galaxyproject/pulsar/pull/360
.. _Pull Request 361: https://github.com/galaxyproject/pulsar/pull/361

.. _Pull Request 351: https://github.com/galaxyproject/pulsar/pull/351
.. _Pull Request 338: https://github.com/galaxyproject/pulsar/pull/338
.. _Pull Request 332: https://github.com/galaxyproject/pulsar/pull/332
.. _Pull Request 337: https://github.com/galaxyproject/pulsar/pull/337
.. _Pull Request 334: https://github.com/galaxyproject/pulsar/pull/334
.. _Pull Request 331: https://github.com/galaxyproject/pulsar/pull/331
.. _Pull Request 321: https://github.com/galaxyproject/pulsar/pull/321
.. _Pull Request 325: https://github.com/galaxyproject/pulsar/pull/325
.. _Pull Request 324: https://github.com/galaxyproject/pulsar/pull/324
.. _Pull Request 322: https://github.com/galaxyproject/pulsar/pull/322
.. _Pull Request 318: https://github.com/galaxyproject/pulsar/pull/318
.. _Pull Request 319: https://github.com/galaxyproject/pulsar/pull/319
.. _Pull Request 312: https://github.com/galaxyproject/pulsar/pull/312
.. _Pull Request 315: https://github.com/galaxyproject/pulsar/pull/315
.. _Pull Request 306: https://github.com/galaxyproject/pulsar/pull/306
.. _Pull Request 297: https://github.com/galaxyproject/pulsar/pull/297
.. _Pull Request 302: https://github.com/galaxyproject/pulsar/pull/302
.. _Pull Request 303: https://github.com/galaxyproject/pulsar/pull/303
.. _Pull Request 301: https://github.com/galaxyproject/pulsar/pull/301
.. _Pull Request 299: https://github.com/galaxyproject/pulsar/pull/299
.. _Pull Request 295: https://github.com/galaxyproject/pulsar/pull/295
.. _Pull Request 294: https://github.com/galaxyproject/pulsar/pull/294
.. _Pull Request 287: https://github.com/galaxyproject/pulsar/pull/287
.. _Pull Request 271: https://github.com/galaxyproject/pulsar/pull/271
.. _Pull Request 274: https://github.com/galaxyproject/pulsar/pull/274
.. _Pull Request 270: https://github.com/galaxyproject/pulsar/pull/270
.. _Pull Request 269: https://github.com/galaxyproject/pulsar/pull/269
.. _Pull Request 266: https://github.com/galaxyproject/pulsar/pull/266
.. _Pull Request 264: https://github.com/galaxyproject/pulsar/pull/264
.. _Pull Request 262: https://github.com/galaxyproject/pulsar/pull/262
.. _Pull Request 259: https://github.com/galaxyproject/pulsar/pull/259
.. _Pull Request 261: https://github.com/galaxyproject/pulsar/pull/261
.. _Pull Request 257: https://github.com/galaxyproject/pulsar/pull/257
.. _Pull Request 256: https://github.com/galaxyproject/pulsar/pull/256
.. _Pull Request 246: https://github.com/galaxyproject/pulsar/pull/246
.. _Pull Request 242: https://github.com/galaxyproject/pulsar/pull/242
.. _Pull Request 232: https://github.com/galaxyproject/pulsar/pull/232
.. _Pull Request 230: https://github.com/galaxyproject/pulsar/pull/230
.. _Pull Request 229: https://github.com/galaxyproject/pulsar/pull/229
.. _Pull Request 228: https://github.com/galaxyproject/pulsar/pull/228
.. _Pull Request 231: https://github.com/galaxyproject/pulsar/pull/231
.. _Issue 227: https://github.com/galaxyproject/pulsar/issues/227
.. _Pull Request 226: https://github.com/galaxyproject/pulsar/pull/226
.. _Pull Request 225: https://github.com/galaxyproject/pulsar/pull/225
.. _Issue 224: https://github.com/galaxyproject/pulsar/issues/224
.. _Pull Request 228: https://github.com/galaxyproject/pulsar/pull/228
.. _Pull Request 226: https://github.com/galaxyproject/pulsar/pull/226
.. _Pull Request 213: https://github.com/galaxyproject/pulsar/pull/213
.. _Pull Request 216: https://github.com/galaxyproject/pulsar/pull/216
.. _Pull Request 225: https://github.com/galaxyproject/pulsar/pull/225
.. _Pull Request 223: https://github.com/galaxyproject/pulsar/pull/223
.. _Pull Request 217: https://github.com/galaxyproject/pulsar/pull/217
.. _Pull Request 218: https://github.com/galaxyproject/pulsar/pull/218
.. _Pull Request 219: https://github.com/galaxyproject/pulsar/pull/219
.. _Pull Request 221: https://github.com/galaxyproject/pulsar/pull/221
.. _Pull Request 202: https://github.com/galaxyproject/pulsar/pull/202
.. _Pull Request 203: https://github.com/galaxyproject/pulsar/pull/203
.. _Pull Request 201: https://github.com/galaxyproject/pulsar/pull/201
.. _Pull Request 190: https://github.com/galaxyproject/pulsar/pull/190
.. _Pull Request 166: https://github.com/galaxyproject/pulsar/pull/166
.. _Pull Request 186: https://github.com/galaxyproject/pulsar/pull/186
.. _Pull Request 187: https://github.com/galaxyproject/pulsar/pull/187
.. _Pull Request 189: https://github.com/galaxyproject/pulsar/pull/189
.. _Pull Request 185: https://github.com/galaxyproject/pulsar/pull/185
.. _Pull Request 184: https://github.com/galaxyproject/pulsar/pull/184
.. _Pull Request 181: https://github.com/galaxyproject/pulsar/pull/181
.. _Pull Request 180: https://github.com/galaxyproject/pulsar/pull/180
.. _da086c9: https://github.com/galaxyproject/pulsar/commit/da086c9
.. _8bd5511: https://github.com/galaxyproject/pulsar/commit/8bd5511
.. _b6278b4: https://github.com/galaxyproject/pulsar/commit/b6278b4
.. _39de377: https://github.com/galaxyproject/pulsar/commit/39de377
.. _f477bc4: https://github.com/galaxyproject/pulsar/commit/f477bc4
.. _Pull Request 178: https://github.com/galaxyproject/pulsar/pull/178
.. _Pull Request 176: https://github.com/galaxyproject/pulsar/pull/176
.. _Pull Request 173: https://github.com/galaxyproject/pulsar/pull/173
.. _Pull Request 174: https://github.com/galaxyproject/pulsar/pull/174
.. _Pull Request 175: https://github.com/galaxyproject/pulsar/pull/175
.. _Pull Request 177: https://github.com/galaxyproject/pulsar/pull/177
.. _Pull Request 172: https://github.com/galaxyproject/pulsar/pull/172
.. _Pull Request 170: https://github.com/galaxyproject/pulsar/pull/170
.. _Pull Request 165: https://github.com/galaxyproject/pulsar/pull/165
.. _Pull Request 164: https://github.com/galaxyproject/pulsar/pull/164
.. _Pull Request 160: https://github.com/galaxyproject/pulsar/pull/160
.. _Pull Request 159: https://github.com/galaxyproject/pulsar/pull/159
.. _Pull Request 157: https://github.com/galaxyproject/pulsar/pull/157
.. _Pull Request 156: https://github.com/galaxyproject/pulsar/pull/156
.. _Pull Request 145: https://github.com/galaxyproject/pulsar/pull/145
.. _Pull Request 146: https://github.com/galaxyproject/pulsar/pull/146
.. _Pull Request 148: https://github.com/galaxyproject/pulsar/pull/148
.. _Pull Request 149: https://github.com/galaxyproject/pulsar/pull/149
.. _Pull Request 153: https://github.com/galaxyproject/pulsar/pull/153
.. _Pull Request 143: https://github.com/galaxyproject/pulsar/pull/143
.. _Pull Request 141: https://github.com/galaxyproject/pulsar/pull/141
.. _Pull Request 136: https://github.com/galaxyproject/pulsar/pull/136
.. _Pull Request 137: https://github.com/galaxyproject/pulsar/pull/137
.. _Pull Request 140: https://github.com/galaxyproject/pulsar/pull/140
.. _Pull Request 139: https://github.com/galaxyproject/pulsar/pull/139
.. _Pull Request 138: https://github.com/galaxyproject/pulsar/pull/138
.. _Pull Request 132: https://github.com/galaxyproject/pulsar/pull/132
.. _Pull Request 130: https://github.com/galaxyproject/pulsar/pull/130
.. _11ce744: https://github.com/galaxyproject/pulsar/commit/11ce744
.. _3573341: https://github.com/galaxyproject/pulsar/commit/3573341
.. _93ab8a1: https://github.com/galaxyproject/pulsar/commit/93ab8a1
.. _929bffa: https://github.com/galaxyproject/pulsar/commit/929bffa
.. _629fdea: https://github.com/galaxyproject/pulsar/commit/629fdea
.. _Pull Request 124: https://github.com/galaxyproject/pulsar/pull/124
.. _Issue 123: https://github.com/galaxyproject/pulsar/issues/123
.. _ad33cb9: https://github.com/galaxyproject/pulsar/commit/ad33cb9
.. _d7c524e: https://github.com/galaxyproject/pulsar/commit/d7c524e
.. _fd82d00: https://github.com/galaxyproject/pulsar/commit/fd82d00
.. _a985107: https://github.com/galaxyproject/pulsar/commit/a985107
.. _38953f3: https://github.com/galaxyproject/pulsar/commit/38953f3
.. _6f4328e: https://github.com/galaxyproject/pulsar/commit/6f4328e
.. _8f7c04a: https://github.com/galaxyproject/pulsar/commit/8f7c04a
.. _cadfc5a: https://github.com/galaxyproject/pulsar/commit/cadfc5a
.. _d262323: https://github.com/galaxyproject/pulsar/commit/d262323
.. _ce0636a: https://github.com/galaxyproject/pulsar/commit/ce0636a
.. _ce9d4f9: https://github.com/galaxyproject/pulsar/commit/ce9d4f9
.. _dc47140: https://github.com/galaxyproject/pulsar/commit/dc47140
.. _7e23d43: https://github.com/galaxyproject/pulsar/commit/7e23d43
.. _60bf962: https://github.com/galaxyproject/pulsar/commit/60bf962
.. _Pull Request 73: https://github.com/galaxyproject/pulsar/pull/73
.. _1017bc5: https://github.com/galaxyproject/pulsar/commit/1017bc5
.. _Pull Request 84: https://github.com/galaxyproject/pulsar/pull/84
.. _140a069: https://github.com/galaxyproject/pulsar/commit/140a069
.. _Pull Request 78: https://github.com/galaxyproject/pulsar/pull/78
.. _Pull Request 80: https://github.com/galaxyproject/pulsar/pull/80
.. _Pull Request 82: https://github.com/galaxyproject/pulsar/pull/82
.. _abbba40: https://github.com/galaxyproject/pulsar/commit/abbba40
.. _00197f2: https://github.com/galaxyproject/pulsar/commit/00197f2
.. _431088c: https://github.com/galaxyproject/pulsar/commit/431088c
.. _e8814ae: https://github.com/galaxyproject/pulsar/commit/e8814ae
.. _fe3e919: https://github.com/galaxyproject/pulsar/commit/fe3e919
.. _2b3942d: https://github.com/galaxyproject/pulsar/commit/2b3942d
.. _fa2b6dc: https://github.com/galaxyproject/pulsar/commit/fa2b6dc
.. _0c61bd9: https://github.com/galaxyproject/pulsar/commit/0c61bd9
.. _86f95ce: https://github.com/galaxyproject/pulsar/commit/86f95ce
.. _Issue 72: https://github.com/galaxyproject/pulsar/issues/72
.. _3cc7f74: https://github.com/galaxyproject/pulsar/commit/3cc7f74
.. _9d43ae0: https://github.com/galaxyproject/pulsar/commit/9d43ae0
.. _Pull Request 62: https://github.com/galaxyproject/pulsar/pull/62
.. _@dannon: https://github.com/dannon
.. _@AndreasSko: https://github.com/AndreasSko
.. _@VJalili: https://github.com/VJalili
.. _@nuwang: https://github.com/nuwang
.. _@afgane: https://github.com/afgane
.. _@bgruening: https://github.com/bgruening
.. _@gmauro: https://github.com/gmauro
.. _@mvdbeek: https://github.com/mvdbeek
.. _@tirkarthi: https://github.com/tirkarthi
.. _@natefoo: https://github.com/natefoo
.. _@nsoranzo: https://github.com/nsoranzo
.. _@SergeyYakubov: https://github.com/SergeyYakubov
.. _@cat-bro: https://github.com/cat-bro
.. _@peterg1t: https://github.com/peterg1t
.. _@neoformit: https://github.com/neoformit
.. _@BorisYourich: https://github.com/BorisYourich
.. _@bernt-matthias: https://github.com/bernt-matthias
.. _@kysrpex: https://github.com/kysrpex
.. _@jmchilton: https://github.com/jmchilton
.. _@martincarrere: https://github.com/martincarrere
.. _@ksuderman: https://github.com/ksuderman
.. _@dSizovs: https://github.com/dSizovs
.. _@jeis4wpi: https://github.com/jeis4wpi
.. _@gkr0110: https://github.com/gkr0110
.. _@martenson: https://github.com/martenson
.. _@gecage952: https://github.com/gecage952
