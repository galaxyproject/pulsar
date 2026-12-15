.. _galaxy_conf:

--------------------
Galaxy Configuration
--------------------

Examples
--------

The most complete and up-to-date documentation for configuring Galaxy job
destinations is Galaxy's ``job_conf.sample.yml`` file (check it out on
`GitHub
<https://github.com/galaxyproject/galaxy/blob/dev/lib/galaxy/config/sample/job_conf.sample.yml>`_).
These examples just provide a different Pulsar-centric perspective on some of
the documentation in that file.

For which Pulsar servers each Galaxy release is expected to work with, see
:ref:`compatibility`.

.. note::

    Galaxy's job configuration was historically expressed as XML
    (``job_conf.xml``). The YAML format (``job_conf.yml``) is now the
    recommended form and is used throughout the examples below. The XML
    form remains supported but is deprecated.

In the YAML schema, what used to be called a *plugin* is configured under
``runners``, and what used to be called a *destination* is configured under
``execution.environments``. Tools are mapped to environments under the
top-level ``tools`` list.

Targeting a Linux Cluster (Pulsar Web Server)
`````````````````````````````````````````````

The following Galaxy ``job_conf.yml`` assumes you have a very typical Galaxy
setup - there is a local, smaller cluster that mounts all of Galaxy's data (so
no need for the Pulsar) and a bigger shared resource that cannot mount Galaxy's
files requiring the use of the Pulsar. This variant routes some larger assembly
jobs to the remote cluster - namely the ``trinity`` and ``abyss`` tools.

.. literalinclude:: files/job_conf_sample_remote_cluster.yml
   :language: yaml

For this configuration, on the Pulsar side, be sure to also set a
``DRMAA_LIBRARY_PATH`` in ``local_env.sh``, install the Python ``drmaa``
module, and configure a DRMAA job manager for Pulsar in ``app.yml`` as described
in :ref:`job_managers`.

Targeting a Linux Cluster (Pulsar over Message Queue)
`````````````````````````````````````````````````````

For Pulsar instances sitting behind a firewall, a web server may be impossible. If
the same Pulsar configuration discussed above is additionally configured with a
``message_queue_url`` of ``amqp://rabbituser:rabb8pa8sw0d@mqserver:5672//`` in
``app.yml``, the following Galaxy configuration will cause this message
queue to be used for communication. This is also likely better for large file
transfers since typically your production Galaxy server will be sitting behind
a high-performance proxy while Pulsar will not.

.. literalinclude:: files/job_conf_sample_mq.yml
   :language: yaml

The ``manager`` param on the ``pulsar_hugenodes`` runner allows for using the
same AMQP server and vhost (in this example, the default ``/`` vhost) between
multiple Pulsar servers, or submitting jobs to multiple managers (see:
:ref:`job_managers`) on the same Pulsar server.

In this example, the ``_default_`` job manager will be used for ``trinity``
jobs, and the ``hugenodes`` job manager will be used for ``abyss`` jobs.

.. note::

    If you only need to define different ``submit_native_specification`` params
    on the same cluster for these tools/environments, it is not necessary to use
    a separate manager - multiple environments can reference the same runner.
    This example is for documentation purposes.

All of the ``amqp_*`` options documented in `app.yml.sample`_ can be specified
as parameters under a ``PulsarMQJobRunner`` runner. These configure Galaxy's
connection to the AMQP server (rather than Pulsar's connection, which is
configured in Pulsar's ``app.yml``). Additionally, specifying the
``persistence_directory`` param controls where AMQP acknowledgement receipts
will be stored on the Galaxy side.

For those interested in this deployment option and new to Message Queues, there
is more documentation in :ref:`galaxy_with_rabbitmq_conf`.

Additionally, Pulsar ships with an RSync and SCP transfer action rather than
making use of the HTTP transport method:

.. literalinclude:: files/job_conf_sample_mq_rsync.yml
   :language: yaml

.. _remote_pulsar_version:

Declaring the Remote Pulsar Version
```````````````````````````````````

When a Pulsar environment in Galaxy's ``job_conf.yml`` sets ``jobs_directory``
(as message queue and relay environments typically do), Galaxy builds the job
setup itself and never asks the remote Pulsar for its version, so its minimum
Pulsar version checks can't be applied. To have Galaxy check against the version
the remote Pulsar is running, set ``remote_pulsar_version`` on that same
environment in Galaxy's ``job_conf.yml`` (nothing changes on the Pulsar side):

.. code-block:: yaml

    execution:
      environments:
        pulsar_mq:
          runner: pulsar_mq
          jobs_directory: /data/pulsar/staging
          remote_pulsar_version: "0.15.16"

Quote the value - YAML reads an unquoted ``0.20`` as the number ``0.2``, so
Pulsar rejects non-string values. Update it when the remote Pulsar is upgraded.
Without it Galaxy assumes a current Pulsar, so declare it for any remote older
than 0.15.13 - older remotes don't understand how Galaxy describes discovered
outputs, and those outputs are silently lost.

Kubernetes, TES, and GCP Batch environments don't need it when
``pulsar_container_image`` is a published ``galaxy/pulsar-pod-staging`` image
(including Galaxy's default) - Pulsar knows the version each was built from.

Targeting GCP Batch, Kubernetes, or TES
```````````````````````````````````````

Check out :ref:`containers` for information on using Pulsar with these
container-native execution environments. The ``pulsar_k8s``, ``pulsar_tes``,
and ``pulsar_gcp`` runners (and corresponding environments) in Galaxy's
``job_conf.sample.yml`` give a starting point for each.

Generating Galaxy Metadata in Pulsar Jobs
`````````````````````````````````````````

This option is often referred to as *remote metadata*.

Typically Galaxy will process Pulsar job outputs and generate metadata on the
Galaxy server. One can force this to happen inside Pulsar jobs (wherever the
Pulsar job runs).  This is similar to the way that non-Pulsar Galaxy jobs work:
job output metadata is generated at the end of a standard Galaxy job, not by the
Galaxy server.

This option comes with a downside that you should be aware of, explained in
`Issue #234 <https://github.com/galaxyproject/pulsar/issues/234>`__. Unless you
are seeing high load on your Galaxy server while finishing Pulsar jobs, it is
safest to use the default (remote metadata disabled).

In order to enable the remote metadata option:

1. Set ``GALAXY_VIRTUAL_ENV`` to the path to Galaxy's virtualenv (or one
   containing Galaxy's dependencies) when starting Pulsar. This can be done in
   the ``local_env.sh`` file. Instructions on setting up a Galaxy virtualenv can
   be found in the `Galaxy Docs <http://docs.galaxyproject.org/>`__.

2. Instruct Pulsar with the path to a copy of Galaxy at the same version as your
   Galaxy server. This can either be done by setting ``GALAXY_HOME`` in
   ``local_env.sh``, or by setting ``galaxy_home`` in ``app.yml``.

3. In the Galaxy ``job_conf.yml`` execution environment(s) you want to enable
   remote metadata on, set the following params:

   .. code-block:: yaml

        remote_metadata: true
        remote_property_galaxy_home: /path/to/galaxy

   and one of either:

   .. code-block:: yaml

        use_metadata_binary: true

   or:

   .. code-block:: yaml

        use_remote_datatypes: false

Simple Windows Pulsar Web Server
````````````````````````````````

Pulsar deployment on Windows is uncommon, but supported. The following Galaxy
``job_conf.yml`` assumes you have deployed a simple Pulsar web server to the
Windows host ``windowshost.examle.com`` on the default port (``8913``) with a
``private_token`` (defined in ``app.yml``) of ``123456789changeme``. Most
Galaxy jobs will just use Galaxy's local job runner but ``msconvert`` and
``proteinpilot`` will be sent to the Pulsar server on
``windowshost.examle.com``. Sophisticated tool dependency resolution is not
available for Windows-based Pulsar servers so ensure the underlying
applications are on Pulsar's path.

.. literalinclude:: files/job_conf_sample_windows.yml
   :language: yaml

This example uses ``PulsarLegacyJobRunner``, which is the Pulsar runner with
default parameters matching those of the old LWR job runner. It disables
features (such as remote dependency resolution and remote metadata) that newer
Pulsar servers handle but Windows-based servers typically cannot. For Linux
Pulsar servers, prefer ``PulsarRESTJobRunner`` (shown in the examples above).

Data Staging
------------

Most of the parameters settable in Galaxy's job configuration file
``job_conf.yml`` are straight forward - but specifying how Galaxy and the Pulsar
stage various files may benefit from more explanation.

``default_file_action`` defined in Galaxy's ``job_conf.yml`` describes how
inputs, outputs, indexed reference data, etc... are staged. The default
``transfer`` has Galaxy initiate HTTP transfers. This makes little sense in the
context of message queues so this should be set to ``remote_transfer``, which
causes Pulsar to initiate the file transfers. Additional options are available
including ``none``, ``copy``, ``remote_copy``, ``hardlink``, and
``remote_hardlink``. The hardlink actions stage files on the client and Pulsar
server respectively. Source and destination must be on the same filesystem,
and changes to either linked file affect the other. Hardlink failures are
reported rather than falling back to copying.

Only hardlink files that nothing writes to during the job. In practice, this
means ``path_types: input``, which covers input datasets with their extra files
and metadata files (for example BAM indexes). Do not use ``hardlink`` or
``remote_hardlink`` as ``default_file_action``, or for the ``metadata``,
``workdir``, ``jobdir`` or output path types. ``metadata`` is Galaxy's job
metadata directory, and remote metadata writes to it. The Galaxy and Pulsar
sides share a hardlinked file, so when the job writes to it, the copy back has
the same source and destination and fails. The job then fails with "Failed to
find or download one or more job outputs from remote server." although the
tool succeeded.

Keep a copying ``default_file_action`` and hardlink inputs with a
``file_action_config`` entry for the shared filesystem's path, as in the
``/data/galaxy`` example below. Files on other filesystems then keep the
default action.

When Galaxy collects outputs with ``copy`` or ``hardlink`` from a shared
filesystem such as NFS, the Galaxy host may briefly not see files a compute
node just wrote, because its NFS client caches directory lookups. Galaxy
therefore retries an output whose source is missing, waiting 2 seconds and
re-reading the source directory before each attempt. The destination parameter
``output_collection_retries`` sets the number of retries (default ``3``; ``0``
disables them). A ``from_work_dir`` output that is still missing after the last
retry is treated as a tool failure, and a warning names the file. Outputs the
Pulsar server stages out itself, such as with ``remote_transfer``, are governed
by the Pulsar manager option of the same name instead (see
:doc:`job_managers`).

In addition to this default - paths may be overridden based on various
patterns to allow optimization of file transfers in production
infrastructures where various systems mount different file stores and file
stores with different paths on different systems.

To do this, the defined Pulsar execution environment in Galaxy's
``job_conf.yml`` may specify a parameter named ``file_action_config``. This
needs to be a config file path (if relative, relative to Galaxy's root) like
``config/pulsar_actions.yaml`` (can be YAML or JSON - but older Galaxy's only
supported JSON). The following captures available options:

.. literalinclude:: files/file_actions_sample_1.yaml
   :language: yaml

Rewriting Container Image Paths for cvmfsexec
`````````````````````````````````````````````

The ``rewrite`` action is also how you remap a Singularity/Apptainer container
image path when the compute node exposes CVMFS at a non-standard path via
``cvmfsexec`` in ``mountrepo`` mode (see :ref:`containers`). Galaxy resolves the
image against the real ``/cvmfs`` on the Galaxy server, but on the compute node
the repository is bind-mounted under the per-job directory, so the image path
baked into the job command must be rewritten. The resolved container image is
remapped via the dedicated ``container`` path type (distinct from the
``unstructured`` tool-parameter paths above). Add the following to the
destination's ``file_actions`` (or ``file_action_config``):

.. code-block:: yaml

   paths:
     - path: /cvmfs/singularity.galaxyproject.org
       path_types: container
       action: rewrite
       source_directory: /cvmfs/singularity.galaxyproject.org
       destination_directory: __PULSAR_JOB_DIRECTORY__/.cvmfsexec/dist/cvmfs/singularity.galaxyproject.org

The ``container`` path type matches only the resolved container image path, so
this rule never affects tool parameters. The ``__PULSAR_JOB_DIRECTORY__`` token
is replaced by the Pulsar server with the absolute per-job directory.

.. note::

    Use ``__PULSAR_JOB_DIRECTORY__`` only in ``path_types: container`` rules.
    Pulsar substitutes it in the job's command line, and a container rewrite
    reaches the command line and nothing else. An ``unstructured`` rule also
    rewrites staged config file contents, where the token is currently left
    unresolved - a known limitation rather than an intended restriction.

When Pulsar cannot stage a job's files it tells Galaxy why, as a runner state
that Galaxy's job resubmission can act on:

* ``input_staging_failed``: an input could not be transferred to Pulsar. The
  tool never ran.
* ``output_staging_failed``: the tool ran, but its outputs could not be
  transferred back. Resubmitting the job runs the tool again.

Galaxy shows the user a short message with the file and the HTTP status, for
example ``Failed to transfer output 'dataset_2.dat': HTTP 502``. Transient
errors, such as a 502 from Galaxy's job files API, are worth resubmitting on.

.. _app.yml.sample: https://github.com/galaxyproject/pulsar/blob/master/app.yml.sample
