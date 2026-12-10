.. _containers:

-------------------------------
Containers
-------------------------------

Overview
-------------------------------

How a tool's container is best run with Pulsar depends on the container runtime:

- **Docker** requires a container host, so containers are either launched by a
  job script on a traditional batch manager (by setting ``docker_enabled`` on
  the Galaxy job environment) or, more cleanly, scheduled directly by a
  container-native backend - Kubernetes, GA4GH TES, GCP Batch, or AWS Batch.
  These backends, and Pulsar's *co-execution* model for them, make up the bulk
  of this page.

- **Singularity/Apptainer** containers are unprivileged and run directly under
  any traditional batch Pulsar manager (DRMAA, CLI, condor, etc.) with no
  container scheduler required. The Galaxy Project distributes prebuilt images
  for tools via CVMFS. See :ref:`singularity_cvmfs` below.

.. _singularity_cvmfs:

Singularity / Apptainer and CVMFS
---------------------------------

Unlike Docker, Singularity_ (and its fork Apptainer_) run containers without a
privileged daemon, so a traditional batch Pulsar - a DRMAA, CLI, condor, or
similar manager - can execute containerized tools directly, with no container
scheduler. Enable it by setting ``singularity_enabled`` on the Galaxy job
environment that targets Pulsar.

Rather than pulling an image per job, the Galaxy Project publishes prebuilt
Singularity images for Bioconda-based tools in a CVMFS repository,
``singularity.galaxyproject.org`` - the ``/cvmfs/singularity.galaxyproject.org/all``
directory holds one image file per tool/version. Pointing Galaxy's container
resolvers at this cache lets jobs resolve to an existing image on ``/cvmfs``
instead of building or pulling one.

Container resolution happens on the Galaxy side, so the Galaxy server needs the
CVMFS repository mounted at ``/cvmfs``. The compute nodes that run the job also
need the image available at that path. The simplest way to provide it is to
mount CVMFS on the compute nodes; the `Galaxy reference data repository
documentation <https://galaxyproject.org/admin/reference-data-repo/>`_ discusses
this and provides instructions. For compute environments where mounting CVMFS is
not possible, ``cvmfsexec`` can access the images (and Galaxy reference data) as
a fully unprivileged user, without root access or special permissions.

Accessing CVMFS with cvmfsexec
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When a compute node cannot mount ``/cvmfs`` system-wide, cvmfsexec_ provides
per-user access to CVMFS repositories. Pulsar can utilize it for each job via a
``cvmfsexec`` option on the job manager in ``app.yml``:

.. code-block:: yaml

   managers:
     _default_:
       type: queued_drmaa
       cvmfsexec:
         mode: mountrepo
         path: /path/to/cvmfsexec
         repositories:
           - data.galaxyproject.org
           - singularity.galaxyproject.org

``path`` is the cvmfsexec self-contained distribution, and ``repositories``
lists the CVMFS repositories to mount for the job. In both modes Pulsar copies
``path`` into each job directory (or, in ``namespace`` mode, into
``launcher_dir``, see below) and runs that copy, which extracts its
``.cvmfsexec`` tree (mount root, sockets and cache) there, so ``path`` must be
the self-extracting distribution built with ``makedist -o``, not the
``cvmfsexec`` script of an unpacked one. Two modes are supported:

``namespace``
    cvmfsexec mounts the repositories into a mount namespace so they are
    available at the real ``/cvmfs``, and the job runs inside that namespace.
    Requires unprivileged user namespaces (or a suitable setuid/fusermount
    fallback) on the compute node. No path rewriting is needed.

``mountrepo``
    For nodes where the mount namespace cannot be created, cvmfsexec
    bind-mounts each repository under ``<job_directory>/.cvmfsexec/dist/cvmfs``
    instead of the real ``/cvmfs``. Because Galaxy resolves the container image
    against the real ``/cvmfs`` and bakes that path into the job command, the
    host-side image path must be rewritten to the mounted location with a Galaxy
    ``file_actions`` rewrite rule on the job destination - see :ref:`galaxy_conf`
    for the example.

``namespace`` is the preferred mode; ``mountrepo`` should typically only be used
when unprivileged user namespaces and fuse mounts are not enabled on the compute
nodes, as discussed in the cvmfsexec_ documentation.

In ``namespace`` mode, ``launcher_dir`` places each job's copy of the launcher,
and with it the ``.cvmfsexec`` tree (mount root, sockets and default cache),
outside the job directory. Use it when job directories live on a shared
filesystem (NFS, Lustre, GPFS): the cvmfsexec README recommends local disk for
the cache, because its many file accesses and locks can overwhelm a shared
filesystem. With the default per-job cache, every job downloads and writes the
repository catalogs it touches; for ``singularity.galaxyproject.org`` the
catalog of ``/all`` alone is about 650 MB.

``launcher_dir`` takes an absolute path or one starting with an environment
variable that is set on the compute node, such as ``$TMPDIR``. The directory
must already exist on the compute node; Pulsar does not create it. Each job
creates a fresh directory there with ``mktemp -d`` (``cvmfsexec-XXXXXX``, mode
0700), prints it to the job's stderr, and removes it when the job ends.

``$TMPDIR`` is often not node-local inside a Pulsar job: Pulsar's job script
sets it to ``<job directory>/tmp`` when the node sets none of ``TMPDIR``,
``TMP`` or ``TEMP``, and Galaxy destinations commonly set ``TMPDIR`` to the
job's temporary directory as well.

Prefer a per-job scratch directory that the scheduler creates on local disk
and removes after the job, such as the private ``/tmp`` of Slurm's
``job_container/tmpfs`` plugin, HTCondor's ``$_CONDOR_SCRATCH_DIR``, or a
site variable such as RWTH's ``$TMPSESS``. The scheduler then removes the
launcher copy and its cache however the job ends.

A fixed node-local path such as ``/local/scratch`` also works, but a job that
is killed with SIGKILL (after the scheduler's grace period, by the OOM killer,
or when the node fails) cannot run its cleanup. Its ``cvmfsexec-XXXXXX``
directory, cache included, then stays behind, so clean such a path with a
node-level rule (for example ``systemd-tmpfiles``) or a scheduler epilog.

Check the ``cvmfsexec: launcher in`` line in the job's stderr to see where the
launcher ran:

.. code-block:: yaml

   cvmfsexec:
     mode: namespace
     path: /path/to/cvmfsexec
     # Better: a per-job directory the scheduler sets, see above.
     launcher_dir: /local/scratch
     repositories:
       - data.galaxyproject.org
       - singularity.galaxyproject.org

Building the self-contained distribution
''''''''''''''''''''''''''''''''''''''''

Creating the self-contained distribution that ``path`` points to is the
responsibility of the deployer; see the cvmfsexec_ documentation for full
details. The simplest configuration that can access the
``singularity.galaxyproject.org`` and ``data.galaxyproject.org`` repositories
is:

#. Run ``./makedist none`` to create a ``dist`` directory.

#. Add the ``data.galaxyproject.org.pub`` and ``galaxyproject.org.pub`` keys
   from the `Galaxy reference data repository documentation
   <https://galaxyproject.org/admin/reference-data-repo/>`_ to
   ``dist/etc/cvmfs/keys``.

#. Place the following in ``dist/etc/cvmfs/default.local``:

   .. code-block:: bash

      CVMFS_HTTP_PROXY="DIRECT"
      CVMFS_SERVER_URL="http://cvmfs1-tacc0.galaxyproject.org/cvmfs/@fqrn@;http://cvmfs1-iu0.galaxyproject.org/cvmfs/@fqrn@;http://cvmfs1-psu0.galaxyproject.org/cvmfs/@fqrn@;http://cvmfs1-ufr0.galaxyproject.eu/cvmfs/@fqrn@;http://cvmfs1-mel0.gvl.org.au/cvmfs/@fqrn@"

#. Run ``./makedist -o /path/to/cvmfsexec`` to create the self-contained
   distribution, and set ``path`` to ``/path/to/cvmfsexec``.

The `galaxyproject.cvmfsexec
<https://github.com/galaxyproject/ansible-role-cvmfsexec>`_ Ansible role can
build the distribution on your Pulsar server for you. For a complete production
example, see how usegalaxy.org `configures and deploys cvmfsexec
<https://github.com/galaxyproject/infrastructure-playbook/blob/4666707a5cfd7587ed5e9ec8f3c7a6b43933b0cb/group_vars/hpc_pulsar_servers/vars.yaml#L188>`_.

Because each job runs its own extracted copy, by default each job also starts
with an empty CVMFS cache inside its job directory, and downloads the container
images and reference data it uses again. To keep a warm cache shared between
jobs, configure a CVMFS `alien cache
<https://cvmfs.readthedocs.io/en/stable/cpt-configure.html#alien-cache>`_ on a
shared scratch filesystem, or set ``CVMFS_CACHE_BASE`` in
``dist/etc/cvmfs/default.local`` to a node-local directory.

The ``cvmfsexec`` option can also be set (or overridden) per Galaxy job
destination via a ``cvmfsexec`` param with the same structure.

.. _Singularity: https://sylabs.io/singularity/
.. _Apptainer: https://apptainer.org/
.. _cvmfsexec: https://github.com/cvmfs/cvmfsexec

Galaxy and Shared File Systems
-------------------------------

Galaxy can be configured to run Pulsar with traditional job managers and just submit jobs
that launch containers. Simply setting ``docker_enabled`` on the job environment in Galaxy's
``job_conf.yml`` file will accomplish this.

There are limitations to using DRM systems that submit job scripts that launch containers,
though. Modern container scheduling environments (AWS Batch or Kubernetes, for instance) are
capable of scheduling containers directly. This is conceptually cleaner, presumably scales better,
and sidesteps all sorts of issues for the deployer and developer such as configuring Docker and
managing the interaction between the DRM and the container host server (i.e. the Docker server).

There are a couple approaches to scheduling containers directly in Galaxy - such as the Galaxy
Kubernetes runner and the Galaxy AWS Batch runner. These approaches require Galaxy to be deployed
alongside the compute infrastructure (i.e. on Amazon with the same EFS volume or inside of Kubernetes
with the same mounts).

These two scenarios and some of their limitations are described below.

.. figure:: gx_aws_deployment.plantuml.svg

   Deployment diagram for Galaxy's AWS Batch job runner.

.. figure:: gx_k8s_deployment.plantuml.svg

   Deployment diagram for Galaxy's Kubernetes job runner.

The most glaring disadvantage of not using Pulsar in the above scenarios is that Galaxy must
be deployed in the same container with the same mounts as the job execution environment. This
prevents leveraging external cloud and multi-cloud compute and makes it unsuitable for
common Galaxy use cases such as large public instances and Galaxy deployments using institutional,
non-cloud storage. Even within the same cloud, a large shared file system can be expensive. Pulsar may
make the use of buckets and similar storage more tractable. Finally, Pulsar offers more
options in terms of how to collect metadata, which can have big implications in terms of metadata.

Co-execution
-------------------------------

Galaxy job inputs and outputs are very flexible, and staging up job inputs, configs, and scripts
and staging down results do not map cleanly to cloud APIs and cannot be fully reasoned about
until job runtime. For this reason, code that needs to know how to stage Galaxy jobs up and down needs
to run in the cloud when the disk isn't shared, and Galaxy cannot do this directly. Galaxy jobs,
however, are typically executed in minimal BioContainers images designed specifically for the tool
being executed and are not appropriate for executing Galaxy code.

For this reason, the Pulsar runners that schedule containers run a Pulsar container beside the tool
container (or before and after it) to stage the job up and down and communicate with Galaxy.

Perhaps the most typical potential scenario is using the Kubernetes Job API along with a message queue
for communication with Galaxy and a BioContainer. A diagram for this deployment would look something
like:

.. figure:: pulsar_k8s_coexecution_mq_deployment.plantuml.svg

The modern Galaxy landscape is much more container driven, but the setup can be simplified to use
Galaxy dependency resolution from within the "pulsar" container. This allows the tool and the staging
code to live side-by-side and results in requesting only one container for the execution from the target
container. The default Pulsar staging container has a conda environment configured out of the box and
has some initial tooling to be connected to a CVM-FS available conda directory.

This one-container approach (staging+conda) is available with or without MQ and on either Kubernetes
or against a GA4GH TES server. The TES version of this with RabbitMQ to mitigate communication looks
like:

.. figure:: pulsar_tes_coexecution_mq_deployment.plantuml.svg

Notice when executing jobs on Kubernetes, the containers of the pod run concurrently. The Pulsar container
will compute a command line and write it out. The tool container will wait for it on boot and execute it
when available, while the Pulsar container expects a return code from the tool container to proceed to
staging out the job. In the GA4GH TES case, three containers are used instead of two, but they run sequentially
one at a time.

Typically, a message queue is needed to communicate between Pulsar and Galaxy, even though the status of the job
could potentially be inferred from the container scheduling environment. This is because Pulsar needs
to transfer information about job state, etc. after the job is complete.

More experimentally this shouldn't be needed if extended metadata is being collected because then the
whole job state that needs to be ingested by Galaxy should be populated as part of the job. In this case
it may be possible to get away without a message queue.

.. figure:: pulsar_k8s_coexecution_deployment.plantuml.svg

Deployment Scenarios
-------------------------------

Kubernetes
~~~~~~~~~~

.. figure:: pulsar_k8s_coexecution_mq_deployment.plantuml.svg

   Kubernetes job execution with a biocontainer for the tool and RabbitMQ for communicating with
   Galaxy.

.. figure:: pulsar_k8s_mq_deployment.plantuml.svg

   Kubernetes job execution with Conda dependencies for the tool and RabbitMQ for communicating with
   Galaxy.

.. figure:: pulsar_k8s_coexecution_deployment.plantuml.svg

   Kubernetes job execution with a biocontainer for the tool and no message queue.

.. figure:: pulsar_k8s_deployment.plantuml.svg

   Kubernetes job execution with Conda dependencies for the tool and no message queue.

GA4GH TES
~~~~~~~~~~

.. figure:: pulsar_tes_coexecution_mq_deployment.plantuml.svg

   GA4GH TES job execution with a biocontainer for the tool and RabbitMQ for communicating with
   Galaxy.

.. figure:: pulsar_tes_mq_deployment.plantuml.svg

   GA4GH TES job execution with Conda dependencies for the tool and RabbitMQ for communicating with
   Galaxy.

.. figure:: pulsar_tes_coexecution_deployment.plantuml.svg

   GA4GH TES job execution with a biocontainer for the tool and no message queue.

.. figure:: pulsar_tes_deployment.plantuml.svg

   GA4GH TES job execution with Conda dependencies for the tool and no message queue.

A Galaxy job configuration (job_conf.yml) for using TES with Pulsar and RabbitMQ might look like:

::

   runners:
      local:
         load: galaxy.jobs.runners.local:LocalJobRunner
      pulsar_tes:
         load: galaxy.jobs.runners.pulsar:PulsarTesJobRunner
         # RabbitMQ URL from Galaxy server.
         amqp_url: <amqp_url>
         # If Pulsar needs to talk to Galaxy at a particular host and port, set that here.
         #galaxy_url: <galaxy_url>

   execution:
      default: pulsar_tes
      environments:
         local:
            runner: local
            local_slots: 1
         pulsar_tes:
            runner: pulsar_tes
            # TES URL to use.
            tes_url: <tes_url>
            pulsar_app_config:
               # This needs to be the RabbitMQ server, but this should be the host
               # and port that your TES nodes would connect to the server via.
               message_queue_url: <amqp_url>

   tools:
   - class: local
     environment: local

For testing on a MacBook with RabbitMQ installed via Homebrew and Docker Desktop available,
and with a Funnel server running locally using its default configuration, the configuration might look like:

::

   runners:
      local:
         load: galaxy.jobs.runners.local:LocalJobRunner
      pulsar_tes:
         load: galaxy.jobs.runners.pulsar:PulsarTesJobRunner
         # RabbitMQ URL from Galaxy server.
         amqp_url: amqp://guest:guest@localhost:5672//
         # Communicate to Pulsar nodes that Galaxy should be accessed on the Docker
         # host - the Macbook.
         galaxy_url: http://host.docker.internal:8080/

   execution:
      default: pulsar_tes
      environments:
         local:
            runner: local
            local_slots: 1
         pulsar_tes:
            runner: pulsar_tes
            # Funnel will run on 8000 by default.
            tes_url: http://localhost:8000
            pulsar_app_config:
               message_queue_url: amqp://guest:guest@host.docker.internal:5672//

   tools:
   - class: local
     environment: local


Google Cloud Platform Batch
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. figure:: pulsar_gcp_coexecution_deployment.plantuml.svg

   GA4GH TES job execution with a biocontainer for the tool and no message queue.

.. figure:: pulsar_gcp_deployment.plantuml.svg

   GA4GH TES job execution with Conda dependencies for the tool and no message queue.

Pulsar job destination options to configure these scenarios:

.. figure:: job_destination_parameters_gcp.png

A Galaxy job configuration (job_conf.yml) for using GCP with Pulsar and RabbitMQ might look like:

::

   runners:
      local:
         load: galaxy.jobs.runners.local:LocalJobRunner
      pulsar_gcp:
         load: galaxy.jobs.runners.pulsar:PulsarGcpBatchJobRunner
         # RabbitMQ URL from Galaxy server.
         amqp_url: <amqp_url>
         # If Pulsar needs to talk to Galaxy at a particular host and port, set that here.
         #galaxy_url: <galaxy_url>

   execution:
      default: pulsar_gcp
      environments:
         local:
            runner: local
            local_slots: 1
         pulsar_gcp:
            runner: pulsar_gcp
            # GCP Project ID to use (required)
            project_id: project-id-here
            # GCP region or zone to use (optional)
            #region: us-central1
            # Max walltime to use in seconds (defaults to 60 * 60 * 24)
            #walltime_limit: 216000
            # GCP Credentials setup.
            #credentials_file: ~/.config/gcloud/application_default_credentials.json
            # Batch jobs are named <job_id_prefix>-<galaxy job id>. The prefix defaults to
            # "pulsar" (or "pulsar-<galaxy_instance_id>") and must follow GCP job name
            # rules: lowercase letters, digits and hyphens, starting with a letter.
            #job_id_prefix: pulsar
            # What stopping a job in Galaxy does to the Batch job: "delete" (default) removes
            # it, "cancel" stops its VMs but keeps the job record and its Cloud Logging output.
            #gcp_kill_action: delete
            pulsar_app_config:
               # RabbitMQ URL the execute nodes should use to connect to the AMQP server.
               message_queue_url: <amqp_url>

   tools:
   - class: local
     environment: local

For testing these configurations - John setup a production-ish RabbitMQ server on
173.255.213.165 with user `john` and password `password` that is accessible from
anywhere. John also opened the router ports to expose their Macbook and set Galaxy
to bind to ``0.0.0.0`` using the `bind` option in the `gunicorn` section of `galaxy.yml`.

The job configuration for this test setup looked something like:

::

   runners:
      local:
         load: galaxy.jobs.runners.local:LocalJobRunner
      pulsar_gcp:
         load: galaxy.jobs.runners.pulsar:PulsarGcpBatchJobRunner
         amqp_url: "amqp://john:password@173.255.213.165/"
         # If Pulsar needs to talk to Galaxy at a particular host and port, set that here.
         galaxy_url: http://71.162.7.202:8080/

   execution:
      default: pulsar_gcp
      environments:
         local:
            runner: local
            local_slots: 1
         pulsar_gcp:
            runner: pulsar_gcp
            project_id: tonal-bloom-123435
            region: us-central1
            walltime_limit: 216000
            pulsar_app_config:
               # RabbitMQ URL the execute nodes should use to connect to the AMQP server.
               message_queue_url: "amqp://john:password@173.255.213.165/"

   tools:
   - class: local
     environment: local


AWS Batch
~~~~~~~~~~

Work in progress.
