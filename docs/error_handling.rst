.. _error_handling:

Error Handling and Resilience (Admin Guide)
============================================

This page documents how Pulsar reacts to operational failures —
RabbitMQ/relay outages, Pulsar restarts, Galaxy unreachability, transient
HTTP errors during staging — and what an administrator needs to configure
or monitor to make those guarantees real.

The single guarantee Pulsar provides is: **for every job submitted by
Galaxy, exactly one terminal status update (** ``complete`` **,**
``failed`` **,** ``cancelled`` **, or** ``lost`` **) is delivered, in
non-decreasing lifecycle order, within bounded time after the underlying
fault clears.**

The mechanisms below combine to deliver that guarantee. Each section names
the configuration knobs, defaults, on-disk artifacts, and operational
signals so you can verify the system is doing what it claims.

.. contents::
   :local:
   :depth: 2

------------------------------------------------------------------------
1. The job lifecycle and where status updates come from
------------------------------------------------------------------------

A job moves through these states (see ``pulsar/managers/status.py``):

::

    preprocessing -> queued -> running -> postprocessing -> complete | failed | cancelled | lost

Status transitions are emitted by the *stateful* manager wrapper
(``pulsar/managers/stateful.py``):

* ``preprocessing`` — the moment the setup message is accepted and the
  staging thread begins; the job directory contains ``launch_config`` but
  not yet ``preprocessed``.
* ``running`` — first call to ``get_status()`` that detects the job has
  begun executing on the underlying runner.
* terminal (``complete``/``failed``/``cancelled``/``lost``) — written as
  the on-disk metadata file ``final_status`` after postprocessing.

All transitions go through a single callback registered by the messaging
binding (``pulsar/messaging/bind_amqp.py`` and
``pulsar/messaging/bind_relay.py``), which writes the payload to the
**status-update outbox** and lets a background drain thread retry the
publish. The synchronous publish path is gone.

------------------------------------------------------------------------
2. The persistent status-update outbox
------------------------------------------------------------------------

Why
~~~

Before this layer existed, a Pulsar that hit a broker hiccup *just* as a
job finished would log the publish exception, kill the postprocess
thread, and leave Galaxy permanently unaware that the job was done. This
was the single largest data-loss path in the lifecycle.

How
~~~

Every status update is written to a per-manager directory before any
attempt to publish:

::

    <persistence_directory>/<manager>-status-outbox/        # AMQP modes
    <persistence_directory>/<manager>-relay-status-outbox/  # relay mode

Each entry is a single JSON file named ``<seq>-<uuid>.json``. ``seq`` is a
monotonic per-outbox counter primed from the maximum seq found on disk at
startup, so a lexically sorted directory listing yields strict FIFO drain
order even after a restart.

A daemon thread (named ``status-outbox-<dir-basename>``) drains pending
entries every few seconds:

* on enqueue success the file is removed only **after** ``publish_fn``
  returns;
* on publish failure the file is left on disk, the drain thread retries on
  the next pass, and ``enqueue`` itself never raises;
* on Pulsar startup the drain thread runs once before consumer threads
  start, so any backlog left by the previous process is delivered first.

If an entry cannot be written, for example because the filesystem is full or
over quota, the outbox holds it in memory. The drain thread retries it in the
same order as the entries on disk, and writes it to disk if publishing fails
and the disk is writable again. An entry held in memory is lost if Pulsar
exits before then.

What this gives you
~~~~~~~~~~~~~~~~~~~

* A broker outage — even one that lasts for minutes or spans a Pulsar
  restart — does not lose a status update. The terminal state sits on
  disk until the broker is reachable again.
* A full disk does not lose a status update either, as long as Pulsar keeps
  running until the update is published or written.
* The postprocess thread cannot be terminated by a publish failure.
* If the broker eventually has to be replaced or wiped, you can simply
  delete the affected outbox directories *after* you accept that those
  updates are lost — no other Pulsar state needs touching.

Configuration
~~~~~~~~~~~~~

* ``persistence_directory`` (yaml, default ``files/persisted_data``) —
  where the outbox lives. **Required** for at-least-once semantics. If
  set to ``__none__`` the outbox is disabled and the legacy synchronous
  publish path is used; do not run production this way.
* ``status_outbox_drain_interval`` (yaml, default ``5.0`` seconds) — how
  often the daemon thread retries pending entries when no immediate
  wakeup has fired.

Monitoring
~~~~~~~~~~

* The directory size of ``<persistence_directory>/*-status-outbox*/`` is
  the natural backpressure signal. Steady state should be 0 entries.
  Sustained growth means the broker (or Galaxy's consumer) is
  unreachable, not that Pulsar is broken.
* The error ``Failed to persist status update to outbox`` means that the
  disk is full or not writable. Free up space before restarting Pulsar: on
  shutdown, ``it is lost when Pulsar exits`` names each job whose status was
  neither published nor written.
* The log line ``Outbox <dir> has N pending messages to retry`` fires on
  startup whenever the previous run left a backlog — alert on it if N
  is non-zero for more than a few drain intervals.

------------------------------------------------------------------------
3. AMQP durability defenses
------------------------------------------------------------------------

When Pulsar talks to RabbitMQ:

* ``amqp_durable`` (**on by default**) declares the ``pulsar`` exchange
  and every per-name queue with ``durable=true``, and stamps publishes
  with ``delivery_mode=2`` (persistent), so setup, kill, and
  status-update messages survive a RabbitMQ restart. This matches
  kombu's own default, which is what Pulsar relied on before the flag
  existed.

  Setting ``amqp_durable: false`` is an explicit opt-out for legacy
  brokers that still permit transient non-exclusive queues. **Do not set
  it on RabbitMQ 4.x**, which rejects such queues outright
  (``Queue.declare`` fails with ``INTERNAL_ERROR``, "Feature
  ``transient_nonexcl_queues`` is deprecated"); the consumer then dies on
  startup and jobs are never picked up.

  The outbox already covers the publisher-side leak (LP1) regardless of
  this setting; durable queues are an extra defense for the
  *broker-restart* case specifically.
* ``amqp_publish_retry: true`` enables kombu's connection-retry policy.
  When set, pulsar fills in bounded defaults (``max_retries: 5``,
  ``interval_start: 1``, ``interval_step: 2``, ``interval_max: 30``) so a
  single transient hiccup is absorbed in-band without round-tripping
  through the outbox drain loop.
* ``amqp_heartbeat`` (``580`` by default) is the heartbeat interval Pulsar
  requests on its consumer connections; the broker negotiates the lower of
  its own proposal and this one, so the effective interval is 60 seconds on
  a stock RabbitMQ. Heartbeats are how a blackholed or firewall-dropped
  connection gets *detected* - without them a half-open connection is only
  noticed on the next write, and the broker keeps counting the dead
  consumer. Setting ``amqp_heartbeat: false`` (or ``0``) disables them in
  both directions; only do that if something else is keeping the connection
  observably alive.
* ``amqp_acknowledge: true`` (off by default) layers an additional
  publisher-confirms protocol on top, with its own UUID store under
  ``<persistence_directory>/amqp_ack-<manager>/``. This is independent of
  the outbox; both can be enabled together for defense-in-depth. UUIDs that
  cannot be written to the store, for example because the disk is full, are
  held in memory until they can be (``Failed to write UUID``), so messages
  are still sent, consumed and acknowledged.

.. note::

   Changing ``amqp_durable`` on an existing deployment is not a hot
   flip in *either* direction: RabbitMQ refuses to redeclare an existing
   queue with mismatched durability. Drain or delete the affected queues
   (e.g. ``rabbitmqctl delete_queue pulsar__setup``; queues are named
   ``pulsar_<manager>__<name>``, or ``pulsar__<name>`` for the default
   manager) before changing the flag. A fresh install needs no action —
   the default is already durable.

------------------------------------------------------------------------
4. pulsar-relay durability defenses
------------------------------------------------------------------------

Relay uses HTTP long-polling with a per-topic *cursor* (``last_message_id``)
that the consumer advances as it reads messages. Without persistence the
cursor would reset on every restart, silently skipping any setup or
status_update messages published while the consumer was down.

Pulsar persists the cursor at:

::

    <persistence_directory>/<manager>-relay-cursor.json

written atomically (rename-temp) on every advance, loaded on startup. The
Galaxy-side ``RelayClientManager`` accepts a ``relay_cursor_path`` keyword
to do the same on the receiver side.

Galaxy job handlers run as separate processes — each one polls the relay
independently and tracks its own cursor — so ``RelayClientManager``
expands the operator-supplied path with a **stable, per-handler
identifier** before passing it to the transport. The suffix is resolved
in this order:

1. ``relay_handler_id`` constructor kwarg (typically
   ``app.config.server_name`` from the Galaxy runner — stable across
   restarts).
2. ``GALAXY_SERVER_NAME`` environment variable (Galaxy's standard
   handler tag, set by the launcher).
3. ``pidNNN`` as a last resort, with a startup ``WARNING`` log: PID is
   unique per process but changes on every restart, so the persisted
   cursor would not be picked up by the next run and the F4 guarantee
   is degraded to "no Galaxy-side cursor persistence."

A shared file would suffer last-writer-wins corruption when two handlers
persist concurrently and could silently rewind another handler's
progress, which is why the suffix is mandatory whenever
``relay_cursor_path`` is set.

The startup capability snapshot is intentionally *advisory* and is excluded
from these durability defenses — it carries no outbox or cursor; a missed
or failed publish simply means Galaxy uses operator-supplied destination
parameters until the next Pulsar restart re-publishes.

------------------------------------------------------------------------
5. Setup-message idempotency
------------------------------------------------------------------------

Setup messages can be redelivered: if Pulsar SIGKILLs after consuming a
setup but before AMQP records the ack, the broker will redeliver to the
next consumer. ``submit_job`` short-circuits the redelivery to a no-op
**only when the prior run can finish on its own**:

* the job has reached a terminal status (``final_status`` metadata
  exists), or
* the job is still tracked by ``active_jobs`` and ``recover_active_jobs``
  will resume it on next get_status().

If the prior run crashed *between* persisting ``launch_config`` and
activating the job — a narrow window — there is no recovery hook, so the
redelivered setup drives a fresh ``preprocess_and_launch`` instead of
silently dropping the work.

This is invisible to admins under normal operation; it surfaces in logs
as ``Ignoring duplicate setup message for job_id <id>``.

------------------------------------------------------------------------
6. Active-job recovery on restart
------------------------------------------------------------------------

Pulsar's stateful manager keeps three persistent indices under
``persistence_directory``, one per phase a job can be interrupted in:

::

    <persistence_directory>/<manager>-preprocessing-jobs/
    <persistence_directory>/<manager>-active-jobs/
    <persistence_directory>/<manager>-postprocessing-jobs/

Each file is a job_id; its existence means the job was in that phase when
the process last ran. A job is entered in the postprocessing index before
it is removed from the launched one, so a kill anywhere in output staging
leaves it in at least one index, and a kill in the overlap leaves it in
both. On startup ``recover_active_jobs`` walks all three and:

1. for jobs in ``-preprocessing-jobs/``, re-reads ``launch_config`` and
   re-launches the preprocessing thread;
2. for jobs in ``-postprocessing-jobs/``, re-reads the terminal status
   recorded in ``final_status`` and stages the outputs again, then sends
   the terminal status update;
3. for jobs in ``-active-jobs/``, calls the manager's
   ``_recover_active_job`` method (e.g. requeue from the persisted
   command line, or re-attach to the DRMAA external id) — unless the job
   already has a ``final_status`` on disk, which means it finished running
   and only its outputs are outstanding. Those are postprocessed as in (2)
   instead; requeueing one would run the tool a second time.

The preprocessing-to-launched handoff does **not** have the same overlap:
the preprocessing entry is removed before the job is submitted to the
runner, so a kill between submission and the ``-active-jobs/`` write leaves
a running job in no index. That window is unrelated to the output-staging
one described here and is not addressed by this recovery path.

Postprocessing is re-run from the start rather than resumed, and it is
re-run even if the job directory already contains a ``postprocessed``
marker: that marker is written whether or not the outputs actually
arrived, so it cannot say what still needs staging. An output may
therefore be uploaded to Galaxy twice.

Two outcomes you should be aware of:

* If recovery cannot reattach to the job (e.g. the DRMAA external id is
  no longer known) Pulsar publishes a single ``lost`` status update and
  removes the active-jobs entry. From Galaxy's perspective the job ended
  with ``lost``; nothing is silently abandoned.
* The ``queued_python`` runner — the one used in the resilience test
  framework — runs jobs as direct Pulsar subprocesses and cannot survive
  a Pulsar SIGKILL. Such a restart yields ``lost``, not ``complete``,
  for the in-flight job. **Use a real DRM (DRMAA/Slurm/Kubernetes) for
  workloads that need to survive Pulsar restarts.** This caveat does not
  extend to postprocessing: by then the job process has already exited,
  so a restart during output staging recovers to the job's real terminal
  status under any runner.

------------------------------------------------------------------------
7. Staging error handling (file transfer to/from Galaxy)
------------------------------------------------------------------------

Pulsar pulls inputs from Galaxy and pushes outputs back over HTTP. Both
sides go through the ``RetryActionExecutor`` with a
``should_retry=is_transient_http_error`` predicate
(``pulsar/client/transport/transient.py``):

* **Transient errors are retried** — 408, 425, 429, 500, 502, 503, 504,
  connection errors, and timeouts. ``preprocess_action_max_retries`` and
  ``postprocess_action_max_retries`` set how often. The default, ``-1``,
  does not retry. ``0`` retries forever. The wait between retries starts
  at 2 s and grows by 2 s, up to 30 s.
* **Permanent errors fail the job** — any 4xx other than the rate-limit
  set above (404, 403, 400, etc.) immediately marks the job ``failed``
  with the upstream HTTP body in the captured stderr.

This is why a misconfigured Galaxy URL or a deleted dataset surfaces as a
single fast ``failed``, while a Galaxy restart or a load-balancer hiccup
recovers transparently after retries.

An output file that does not exist when Pulsar stages it out is not a
transfer error and gets none of these retries. Pulsar re-checks it
``output_collection_retries`` times (default ``3``), 2 seconds apart, re-reading
the directory so a lagging NFS client sees a file the compute node just
wrote. A tool that exited with a non-zero code gets no re-checks. A
``from_work_dir`` output still missing after that is a tool failure
and only logged. A regular output the tool did not write is not in the
output directory listing, so Pulsar never tries to stage it out.

Configuration knobs (per-manager YAML):

* ``preprocess_action_max_retries`` / ``postprocess_action_max_retries``
* ``preprocess_action_interval_start`` / ``_step`` / ``_max``
* ``preprocess_action_should_retry`` (advanced — replaces the default
  predicate; only do this if you understand which errors are safe to
  retry in your environment)
* ``output_collection_retries`` - checks for a missing output file
  before it counts as not produced (default ``3``; ``0`` disables them)
* ``preprocess_max_concurrent`` / ``postprocess_max_concurrent`` cap how
  many of the manager's jobs transfer at once (unset is unlimited, and a
  value below 1 is rejected at startup).
  They apply per manager and only to transfers Pulsar makes itself. A job
  keeps its slot while it backs off between retries, so a cap combined with
  long or unbounded retries lets jobs stuck on a failing endpoint hold up
  the rest. Queued jobs are left for recovery when Pulsar shuts down.
* ``staging_pause_file``, ``staging_circuit_failures`` and
  ``staging_circuit_probe_interval`` hold staging during an outage. See
  below.

Galaxy outages
~~~~~~~~~~~~~~

Each staged file has its own retries. A long Galaxy outage uses them up,
and the job fails. Pulsar can hold staging until Galaxy is back instead.
A held transfer does not use its retries.

**Pause file.** Create the file before a planned downtime and remove it
after. While the file exists, no staging transfer starts. ::

    touch files/persisted_data/staging_paused   # before the downtime
    rm files/persisted_data/staging_paused      # after the downtime

The default path is ``<persistence_directory>/staging_paused``. Set
``staging_pause_file`` to use a different file.

Running jobs continue, and can complete as normal while staging
is paused. Their outputs are staged out when you remove the file. This is
better than stopping Pulsar during the downtime. While Pulsar is stopped,
jobs that finish can disappear from the DRM, with no accounting.

**Circuit breaker.** Set ``staging_circuit_failures: N`` to hold staging
automatically. After N failed transfers in a row to one host, Pulsar holds
all transfers to that host. Only failures that show the host is down
count, for example connection errors, timeouts and 502 to 504. Every
``staging_circuit_probe_interval`` seconds (default 60), Pulsar tries one
transfer. When it succeeds, all held transfers continue. Outputs that
Pulsar uploads straight to an object store count for the object store's
host, not for Galaxy.

The first N failures still use retries. Set
``preprocess_action_max_retries`` and ``postprocess_action_max_retries`` to
``0`` or to at least N - 1. Pulsar logs a warning at startup if they are
lower.

Both methods need the outage to look temporary. If a maintenance page
returns a permanent error such as 403 or 404, transfers fail at once. If
Pulsar shuts down, held jobs stop and Pulsar stages them again after the
restart.

------------------------------------------------------------------------
8. Status-update ordering guarantees
------------------------------------------------------------------------

Pulsar (sender side)
~~~~~~~~~~~~~~~~~~~~

Within one Pulsar instance, status updates for a given job are emitted in
strict lifecycle order, and the outbox drains them in strict FIFO via the
monotonic seq prefix described above. That ordering is preserved across
process restarts: pending entries from the previous run drain before any
new entries from the new run, because their seqs are smaller.

Galaxy (receiver side)
~~~~~~~~~~~~~~~~~~~~~~

The broker can re-deliver a message whose ack was lost, and the relay
backend can replay messages a client claims it has not yet seen. Galaxy
must therefore enforce two invariants:

1. **Dedupe by** ``(job_id, status)``. The pulsar status-update payload
   for a given (job_id, status) is idempotent in content, so a duplicate
   is safe to drop.
2. **A terminal status is a sink.** Once Galaxy has recorded a terminal
   status for a job, drop any further updates for that job — both
   non-terminal regressions (a stale ``running`` arriving late) and
   conflicting later terminals (a delayed ``failed`` after ``complete``).

The reference implementation of these rules is the
``StatusRecorder`` class in
``pulsar/testing/recorder.py``; treat it as the canonical
behavior to mirror in production Galaxy.

Explicit Galaxy-side resets
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Operators (or Galaxy itself) sometimes need to reset a job's state — for
example resubmitting after a ``cancel`` or restarting a ``failed`` job.
Such a transition deliberately re-enters a non-terminal state from a
terminal one and would be rejected by the regression guard above.

The agreed escape hatch is a ``_galaxy_reset_token`` field in the status
payload (any truthy value, intended to be unique per reset event):

* the receiver treats the update as the start of a fresh epoch for that
  ``job_id``;
* prior transitions are forgotten for the *current-state* view of the
  job;
* the audit log retains the full observed history.

Pulsar itself does not emit reset tokens. Galaxy is the authority on what
constitutes a reset.

------------------------------------------------------------------------
9. Failure-mode → outcome cheat sheet
------------------------------------------------------------------------

=================================================  ====================================  ===========================================================================
Failure                                            Recovery mechanism                    What you see in logs / on disk
=================================================  ====================================  ===========================================================================
Broker brief disconnect                            kombu/relay reconnect loop            ``recoverable_exceptions`` log; queue drains on reconnect
Broker down for minutes                            outbox holds terminal status          outbox dir size > 0 until reconnect; warns on next drain
RabbitMQ crash + restart (default, durable)        durable queues + delivery_mode=2      no Pulsar-side log; messages restored from broker disk
RabbitMQ crash + restart (durability opted out)    outbox replays publisher side         in-flight inbound msgs are lost broker-side; outbound resume from outbox
Persistence directory full or over quota           statuses and UUIDs held in memory     ``Failed to persist status update`` errors; lost if Pulsar exits before space is freed
Pulsar SIGKILL during preprocessing                ``-preprocessing-jobs/`` recovery     ``Failed to find launch parameters`` warning if missing
Pulsar SIGKILL during running (DRM)                ``-active-jobs/`` recovery            re-attach via runner; no status change visible to Galaxy
Pulsar SIGKILL during running (queued_python)      job dies, ``lost`` reported           one ``lost`` status update; admin should know this runner
Pulsar SIGKILL during output staging               ``-postprocessing-jobs/`` recovery    ``was interrupted while postprocessing`` info log; outputs staged again
Pulsar SIGKILL after publish, before outbox clear  outbox replay on restart              ``Outbox ... has N pending messages to retry`` warning
Galaxy 5xx during input download                   transient retry                       ``Failed to execute action[...], retrying`` info logs
Galaxy 4xx during input download                   fail-fast, ``failed`` reported        single ``failed`` status; HTTP body in job stderr
Galaxy down for hours during staging               pause file or circuit breaker         ``Holding ...`` info logs; jobs stage once Galaxy is back
Galaxy unreachable during status_update            outbox holds, broker buffers          same as broker outage from Pulsar's perspective
Both Pulsar and broker restart together            outbox (+ durable queues if enabled)  everything resumes once both are up; ordering preserved
=================================================  ====================================  ===========================================================================

------------------------------------------------------------------------
10. Verifying resilience in your environment
------------------------------------------------------------------------

The repo includes a docker-compose-based resilience suite under
``test/resilience/`` that exercises every failure mode above end-to-end
against a real RabbitMQ, ``ghcr.io/mvdbeek/pulsar-relay``, and toxiproxy
fault injection. Before relying on this guide in production, run::

    docker compose -f test/resilience/docker-compose.yml up -d --build
    pytest test/resilience -v

Dozens of scenarios pass across the ``amqp``, ``amqp_ack``, and ``relay`` modes.
See ``test/resilience/README.md`` for layout, what each scenario asserts,
and how to add new ones (e.g. for a custom runner).

------------------------------------------------------------------------
11. Tunables, defaults, and where they live
------------------------------------------------------------------------

================================  =======================================  ====================================================================
Setting                           Default                                  Effect
================================  =======================================  ====================================================================
``persistence_directory``         ``files/persisted_data``                 outbox + active-jobs + relay cursor live here
``status_outbox_drain_interval``  ``5.0`` (seconds)                        background outbox retry cadence
``amqp_durable``                  ``true``                                 durable queues + delivery_mode=2; opt out only on legacy brokers
``amqp_publish_retry``            unset (off)                              kombu publish retry; defaults bounded when on
``amqp_acknowledge``              ``false``                                additional publisher-confirms layer
``amqp_consumer_timeout``         ``0.2``                                  consumer drain_events timeout (responsiveness)
``amqp_heartbeat``                ``580`` (negotiated down)                consumer-connection heartbeat interval; false/0 disables
``message_queue_publish``         ``true``                                 disable to make Pulsar receive-only
``message_queue_consume``         ``true``                                 disable to make Pulsar send-only
``ensure_cleanup``                ``false``                                join consumer threads on shutdown
================================  =======================================  ====================================================================

For deep debugging set ``logging.loggers.pulsar.level: DEBUG`` in
``server.ini`` (the resilience tests run with INFO and grep for the bind
and outbox log lines as readiness signals — the same pattern works for
production health checks).
