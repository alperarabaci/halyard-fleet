# Halyard Beacon — design outline

**Status:** [Beacon](https://github.com/halyard-fleet/halyard-beacon) exists. It records on the
server and sends nothing yet. This page began as the outline it was built from, and stays for what
touches the other two parts; for how Beacon works, its own documentation is the one to read.

## What it is

[Halyard Fleet](halyard-fleet.md) follows a piece of work until it is pushed. After that the work goes to a server,
and nothing in Halyard knows whether it arrived, or what happened to it once it did.

Beacon is the part that stands on the server. It says what is running there, when that changed, and
what happened afterwards, and sends it to [Halyard Cloud](halyard-cloud.md), where it meets what
Fleet recorded about the same work.

A beacon is a fixed light that says where something is. It steers nothing. It is not called an
agent because in Halyard an agent is a coding agent, and the word would mean two things.

Beacon is for projects deployed as containers.

## What it is responsible for

1. **What runs now.** Each service on the server, the image and tag it runs, and the commit that
   image was built from.
2. **Each deployment.** When a service started running a different version: when, which service,
   from which version to which.
3. **What happened after.** A container that exits, restarts or turns unhealthy, with the version
   it was running and, where there is one, the exit code.
4. **Being heard from.** A report at a steady interval even when nothing changed, so that silence
   from Beacon is never read as a quiet server.

## What it never does

- Change anything on the server. It starts, stops, pulls and runs nothing.
- Know what a task, a label or a forge is. It knows versions and containers; Cloud does the rest.
- Read a container's environment, its logs or its files.
- Listen. It opens no port; every connection is one it makes.
- Stand in the way. If Beacon is down, deployments go on exactly as before. Only the record has a
  gap, and the gap is visible.

## The project does not adapt to it

The intent is that Beacon is attached to a server and works, the way a monitoring agent is attached
to a process: the application is not changed, and its deployment is not rewritten around Beacon.

One thing is asked of the build, and it is worth having with or without Beacon: **a version says
which commit it is.** The image carries it in the standard label
`org.opencontainers.image.revision`, and the repository it is in beside it, in
`org.opencontainers.image.source`. Beacon passes both as they are written, with the image's name and
tag. A version with no label is still reported; Cloud shows it unattached and guesses nothing.

## How it works

1. On start it lists the containers and sends a first `running` report.
2. It follows the container runtime's event stream.
3. A service whose container starts with an image other than the one it ran before has been
   deployed. Each service is a record of its own; reading several that changed close together as one
   deployment is Cloud's.
4. A container that exits, restarts or changes health is reported with the version it was running.
   A restart on the same image is a restart, not a deployment.
5. At a steady interval it sends `running` again.
6. What cannot be sent is kept on disk and sent later, in order.

## What it sends

Field by field, in
[Beacon's own list](https://github.com/halyard-fleet/halyard-beacon/blob/main/docs/records.md). In
short:

| Record | Says |
|---|---|
| `running` | what is on the server now, for each service: its version, state, health, and since when |
| `deployed` | a service started running another version, and in `before` the one it ran until then |
| `recreated` | a service got a new container on the version it already ran |
| `exited`, `restarted`, `unhealthy`, `healthy` | what a container did, and the exit code where there is one |
| `gap` | Beacon was not watching, from one time to another |

- Every record has an `id` of its own, so sending one twice is harmless, and the `server`, its
  `environment` and the id of the `beacon` that wrote it: a server that is renamed is still the same
  one.
- A **version** is four fields: `image`, `image_id`, `revision` and `source`.
- A **service** is its Compose project and name, `shop/api`. One given an id of its own, in
  `service_id`, keeps its history through a rename.
- `inferred` marks what Beacon worked out after being away: its time is when Beacon noticed.

None of them holds text from inside a container.

## Reaching the container runtime without reaching secrets

**The requirement: Beacon must not be able to read a container's environment.** Not "does not" —
cannot. Secrets live there, and a small observer is not worth a new way to reach them.

What the Docker API shows, by what is asked of it:

| Call | Shows |
|---|---|
| the event stream | start, exit (with code), health changes, the image and name, the container's labels — and the command line of every `exec`, health probes included |
| the container list | name, image, state, status, labels, ports, mount paths, the container's start command |
| inspecting one container | all of that **and its environment** |
| logs, exec, archive | whatever the application prints or holds |
| anything that writes | the server: whoever may create a container may mount the host's disk in it |

Two things follow. Access to the socket is access to the machine, and mounting the socket read-only
does not change that: the flag covers the socket file, not what may be asked through it. And the
line between safe and unsafe runs *inside* the container calls — the list is safe, inspecting one is
not — so a filter that allows "containers" as a whole allows the environment.

Beacon was built on **A**, with a filter of its own that is stricter than the one described here: it
passes nothing on. It asks the runtime two fixed questions and writes the answer itself, from a fixed
set of fields. C may join it later, for the stages A cannot see. The alternatives stay written down
for the reasons they were weighed.

### A. A filter in front of the socket

Beacon never touches the socket. A small filter does, and lets through exactly two calls: the
container list, and the event stream with its event types pinned to start, exit and health. Every
other path and every other method is refused, inspection included.

- *Beacon can read:* names, images, states, labels, mount paths, start commands.
- *Still exposed:* a secret a project put in a label or passed on a command line. Neither belongs
  there, and Beacon's documentation should say so.
- *The cost:* the filter is now the piece that holds the socket. It has to be small, pinned to a
  version and readable in one sitting.
- *The rule that makes it tight:* what can reach the socket cannot reach the network, and what can
  reach the network cannot reach the socket. The filter has no way out; Beacon has no socket.

This is the only alternative that observes from outside *and* meets the requirement by enforcement.

### B. The socket itself, and restraint

Beacon mounts the socket and only ever asks for the list and the events.

- *Simplest to run:* one container, nothing else.
- *Does not meet the requirement:* the limit is in Beacon's code. A fault in Beacon, or in anything
  Beacon depends on, is a fault with the whole machine in reach.

Listed so that it is not reached for by accident.

### C. The deployment says what it did

Beacon has no access to the runtime at all. The step that deploys — a script, a pipeline job — ends
by telling Beacon what it deployed and how each of its stages ended.

- *Beacon can read:* only what it is told.
- *Knows what watching cannot:* whether a migration or a seed stage passed. Those happen inside a
  deployment and leave no container event of their own.
- *The cost:* the project adapts, by one line in its deployment. A deployment made by hand around
  that step is not seen. Nothing is seen afterwards: a container that dies an hour later is silent.

### D. Asking the services

Beacon calls each service's health address over HTTP, from a list in its configuration.

- *Beacon can read:* what a health address answers — up or down, and the version if the service
  says it.
- *The cost:* a list to keep, and no deployment unless a service reports its version.

### Side by side

| | A. filter | B. socket | C. told | D. asked |
|---|---|---|---|---|
| Environment out of reach | yes, enforced | no | yes | yes |
| Project unchanged | yes | yes | no | mostly |
| Sees a deployment | yes | yes | yes | only by version |
| Sees stages inside a deployment | no | no | yes | no |
| Sees what happens afterwards | yes | yes | no | yes |
| Sees a deployment made by hand | yes | yes | no | by version |

A and C answer different questions and can live together: A for what runs and whether it stays up,
C for how the stages of a deployment ended.

A runtime that runs without root narrows every alternative: its socket is then worth one user, not
the machine. That is a property of the server, not something Beacon can ask for.

## Sending to Cloud

- Outward only, over an encrypted connection, with a token that can do one thing: write this
  server's Beacon records.
- Cloud out of reach is normal, not an error. Records wait on disk and go in order when it is back.
- Cloud need not have a public address. Where it has none, the two need a path between them — a
  private network, or a place both can reach. Which is open; what is not open is that Beacon does
  not start listening to make it easier.

## Open

- Whether C is added beside A.
- The path to a Cloud that has no public address.
